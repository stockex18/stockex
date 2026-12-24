"""Trade match detector: different clients trading the same contract at about
the same time and size. Report-only — it never blocks or changes anything.

Added at the client's request (Dec 2026). Rules agreed with the client:

  * Same instrument   the exact same contract (same token: symbol, strike and
                      expiry). NIFTY 24000 CE and NIFTY 24100 CE never match.
  * Time              within `window_sec` of each other, before OR after
                      (client: "1 minute before and 1 minute after" → 60).
  * Side              both. Opposite sides (one BUY, one SELL) → HIGH; all on
                      the same side → MEDIUM. Either can be switched off.
  * Quantity          within `qty_tolerance_pct` of each other, measured
                      against the larger of the two (75 vs 80 matches at 10%;
                      75 vs 1500 does not).
  * Who               every client against every other, regardless of broker
                      or admin. Demo accounts are left out.
  * From when         new trades only: the first scan starts at "now".

Only trades the CLIENT decided count: their own orders (including the Exit
button, which sends a square-off from WEB), plus stop-loss / target hits on
levels they set. System closes — stop-outs, the end-of-day carry square-off,
admin force-closes / kill switch, orders an admin placed on a client's behalf,
and expiry settlements (no order at all) — close many accounts at the same
instant by design, and would flood the page with matches nobody made.

How it runs (leader worker only, every SCAN_INTERVAL_SEC):

  1. Read the trades executed since the last scan's cursor, up to
     `now − window − SETTLE_SEC`: a trade can only be judged once the minute
     AFTER it has passed, so an alert appears about `window_sec` after the
     trade.
  2. For each contract among them, read every trade on it in
     [earliest − window, latest + window] (indexed on instrument.token +
     executed_at) and pair them in memory.
  3. A pair already inside one alert is not reported again. A trade already
     in an alert pulls its new partners into that alert while the alert spans
     at most 2 × window; otherwise it starts a new one. So three clients on
     the same trade make ONE alert, and a busy contract does not chain into a
     single alert that runs all day.
  4. The super admin gets one `trade_match` event per scan that found
     something (toast + menu badge), never one per pair.
"""

from __future__ import annotations

import asyncio
import logging
import time as _t
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any

from beanie import PydanticObjectId
from bson import Decimal128
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from app.models.order import Order
from app.models.platform_setting import PlatformSetting, SettingType
from app.models.trade import Trade
from app.models.trade_match import MatchLeg, MatchSeverity, MatchStatus, TradeMatchAlert
from app.models.user import User
from app.services.admin_events import publish_admin_event
from app.utils.time_utils import IST, now_utc

logger = logging.getLogger(__name__)

SCAN_INTERVAL_SEC = 10.0
#: Extra wait past the window before a trade is judged, so a fill written a
#: moment late still lands inside its partner's window.
SETTLE_SEC = 5.0
#: Most trades judged per scan. A backlog (after a restart) drains over the
#: following scans.
BATCH = 2000
#: Most legs one alert holds.
MAX_LEGS = 50

RULES_KEY = "trade_match.rules"
CURSOR_KEY = "trade_match.cursor"

DEFAULT_RULES: dict[str, Any] = {
    "enabled": True,
    "window_sec": 60,
    "qty_tolerance_pct": 10.0,
    "same_side": True,
    "opposite_side": True,
}

#: `Order.placed_from` of the system's own close paths and of admins acting on
#: a client's account. Anything else (WEB / MOBILE / API) is the client.
_SYSTEM_SOURCES = {
    "ADMIN",
    "ADMIN_KILL_SWITCH",
    "RISK_ENFORCER",
    "INTRADAY_ROLLOVER",
    "OVERNIGHT_DISABLED_CLOSE",
}
#: Stamped system reasons. NOT "AUTO" derived by `order_reason_code`: the
#: client's own Exit button sends `is_squareoff` from WEB, which that helper
#: reads as AUTO — on 24 Dec 2026 that was 105 of a week's 240 real trades.
_SYSTEM_REASONS = {"STOP_OUT", "AUTO", "ADMIN_CLOSE"}
#: A stop-loss / target the client set fires through the risk enforcer, but
#: the level was the client's choice, so it counts.
_CLIENT_LEVELS = {"SL_HIT", "TP_HIT"}


def client_decided(order: Any) -> bool:
    """Did the client decide this order (not a system or admin close)?"""
    if order is None or getattr(order, "is_demo", False):
        return False
    reason = str(getattr(order, "close_reason", None) or "").upper()
    if reason in _CLIENT_LEVELS:
        return True
    if reason in _SYSTEM_REASONS:
        return False
    return str(getattr(order, "placed_from", "") or "").upper() not in _SYSTEM_SOURCES


# ── Rules ──────────────────────────────────────────────────────────────


def clean_rules(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Defaults filled in and every value clamped to a sane range."""
    r = dict(DEFAULT_RULES)
    for k, v in (raw or {}).items():
        if k in r and v is not None:
            r[k] = v
    try:
        r["window_sec"] = max(1, min(600, int(r["window_sec"])))
    except (TypeError, ValueError):
        r["window_sec"] = DEFAULT_RULES["window_sec"]
    try:
        r["qty_tolerance_pct"] = max(0.0, min(100.0, float(r["qty_tolerance_pct"])))
    except (TypeError, ValueError):
        r["qty_tolerance_pct"] = DEFAULT_RULES["qty_tolerance_pct"]
    for k in ("enabled", "same_side", "opposite_side"):
        r[k] = bool(r[k])
    return r


_rules_cache: tuple[dict[str, Any], float] | None = None


async def get_rules() -> dict[str, Any]:
    global _rules_cache
    if _rules_cache and _t.monotonic() - _rules_cache[1] < 30:
        return dict(_rules_cache[0])
    try:
        row = await PlatformSetting.find_one(PlatformSetting.setting_key == RULES_KEY)
        rules = clean_rules(row.setting_value if row is not None else None)
    except Exception:  # noqa: BLE001 — a settings read must never stop the scan
        rules = dict(DEFAULT_RULES)
    _rules_cache = (rules, _t.monotonic())
    return dict(rules)


async def save_rules(patch: dict[str, Any]) -> dict[str, Any]:
    global _rules_cache
    rules = clean_rules({**(await get_rules()), **(patch or {})})
    row = await PlatformSetting.find_one(PlatformSetting.setting_key == RULES_KEY)
    if row is None:
        row = PlatformSetting(
            setting_key=RULES_KEY,
            setting_value=rules,
            setting_type=SettingType.JSON,
            description="Trade match detector rules",
            category="risk",
        )
    else:
        row.setting_value = rules
    await row.save()
    _rules_cache = None
    return rules


# ── Cursor ─────────────────────────────────────────────────────────────


def _aware(dt: datetime) -> datetime:
    """UTC-aware. Production Mongo returns aware datetimes; anything naive
    (an older row, a test double) is UTC by the platform's convention."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _aware_trades(trades: list[Trade]) -> list[Trade]:
    for t in trades:
        t.executed_at = _aware(t.executed_at)
    return trades


async def _get_cursor() -> tuple[datetime, str] | None:
    row = await PlatformSetting.find_one(PlatformSetting.setting_key == CURSOR_KEY)
    if row is None or not isinstance(row.setting_value, dict):
        return None
    try:
        ts = _aware(datetime.fromisoformat(row.setting_value["ts"]))
        return ts, str(row.setting_value.get("id") or "")
    except (KeyError, TypeError, ValueError):
        return None


async def _set_cursor(ts: datetime, trade_id: str) -> None:
    val = {"ts": ts.isoformat(), "id": trade_id}
    row = await PlatformSetting.find_one(PlatformSetting.setting_key == CURSOR_KEY)
    if row is None:
        row = PlatformSetting(
            setting_key=CURSOR_KEY,
            setting_value=val,
            setting_type=SettingType.JSON,
            description="Trade match detector: last trade judged",
            category="risk",
        )
    else:
        row.setting_value = val
    await row.save()


# ── Matching (pure, unit-tested) ──────────────────────────────────────


def _qty_ok(q1: float, q2: float, tol_pct: float) -> bool:
    big = max(abs(q1), abs(q2))
    if big == 0:
        return True
    return abs(abs(q1) - abs(q2)) <= big * tol_pct / 100.0


def _side(t: Any) -> str:
    a = getattr(t, "action", "")
    return str(getattr(a, "value", a)).upper()


def is_pair(a: Any, b: Any, rules: dict[str, Any]) -> bool:
    """Do trades `a` and `b` match under `rules`? Symmetric."""
    if a.user_id == b.user_id:
        return False
    if a.instrument.token != b.instrument.token:
        return False
    if abs((a.executed_at - b.executed_at).total_seconds()) > rules["window_sec"]:
        return False
    if not _qty_ok(float(a.quantity), float(b.quantity), rules["qty_tolerance_pct"]):
        return False
    same = _side(a) == _side(b)
    return rules["same_side"] if same else rules["opposite_side"]


def severity_of(sides: set[str]) -> MatchSeverity:
    return MatchSeverity.HIGH if {"BUY", "SELL"} <= sides else MatchSeverity.MEDIUM


# ── Scan ───────────────────────────────────────────────────────────────


async def _demo_ids() -> set[PydanticObjectId]:
    return set(await User.get_motor_collection().distinct("_id", {"is_demo": True}))


async def _client_decided(trades: list[Trade]) -> set[PydanticObjectId]:
    """Trade ids whose order the client decided (see module docstring)."""
    order_ids = list({t.order_id for t in trades if t.order_id})
    if not order_ids:
        return set()
    orders = {
        o.id: o
        for o in await Order.find({"_id": {"$in": order_ids}}).to_list()
    }
    return {
        t.id for t in trades if client_decided(orders.get(t.order_id) if t.order_id else None)
    }


def _price_positive(t: Trade) -> bool:
    try:
        return float(str(t.price)) > 0
    except (TypeError, ValueError):
        return False


async def _legs_for(trades: list[Trade]) -> dict[PydanticObjectId, MatchLeg]:
    """Leg rows (with client name and owner) for these trades."""
    uids = list({t.user_id for t in trades})
    users = {u.id: u for u in await User.find({"_id": {"$in": uids}}).to_list()}
    owner_ids = list(
        {u.assigned_broker_id for u in users.values() if u.assigned_broker_id}
        | {u.assigned_admin_id for u in users.values() if u.assigned_admin_id}
    )
    owners = (
        {o.id: o for o in await User.find({"_id": {"$in": owner_ids}}).to_list()}
        if owner_ids
        else {}
    )

    def owner_of(u: Any) -> tuple[str, str]:
        if u is None:
            return "", ""
        if u.assigned_broker_id and u.assigned_broker_id in owners:
            b = owners[u.assigned_broker_id]
            kind = "Sub-broker" if (getattr(b, "broker_ancestry", None) or []) else "Broker"
            return kind, (b.full_name or b.user_code or "")
        if u.assigned_admin_id and u.assigned_admin_id in owners:
            a = owners[u.assigned_admin_id]
            return "Admin", (a.full_name or a.user_code or "")
        return "Direct", ""

    out: dict[PydanticObjectId, MatchLeg] = {}
    for t in trades:
        u = users.get(t.user_id)
        kind, name = owner_of(u)
        out[t.id] = MatchLeg(
            trade_id=t.id,
            trade_number=t.trade_number or "",
            order_id=t.order_id,
            user_id=t.user_id,
            user_code=(u.user_code if u else "") or "",
            user_name=(u.full_name if u else "") or "",
            owner_kind=kind,
            owner_name=name,
            action=_side(t),
            quantity=float(t.quantity),
            price=t.price if isinstance(t.price, Decimal128) else Decimal128(str(t.price)),
            executed_at=t.executed_at,
        )
    return out


def _refresh(alert: TradeMatchAlert) -> None:
    alert.legs.sort(key=lambda lg: lg.executed_at)
    alert.user_ids = list(dict.fromkeys(lg.user_id for lg in alert.legs))
    alert.user_codes = list(dict.fromkeys(lg.user_code for lg in alert.legs if lg.user_code))
    alert.client_count = len(alert.user_ids)
    alert.first_at = alert.legs[0].executed_at
    alert.last_at = alert.legs[-1].executed_at
    alert.span_sec = round((alert.last_at - alert.first_at).total_seconds(), 3)
    alert.severity = severity_of({lg.action for lg in alert.legs})


async def _contract_pool(
    token: str, anchors: list[Trade], demo: set[PydanticObjectId], w: timedelta
) -> list[Trade]:
    """Every client-decided, non-demo trade on `token` that can pair with
    one of `anchors`."""
    lo = min(a.executed_at for a in anchors) - w
    hi = max(a.executed_at for a in anchors) + w
    pool = _aware_trades(
        await Trade.find(
            {"instrument.token": token, "executed_at": {"$gte": lo, "$lte": hi}}
        ).to_list()
    )
    pool = [t for t in pool if t.user_id not in demo and _price_positive(t)]
    if len({t.user_id for t in pool}) < 2:
        return []
    decided = await _client_decided(pool)
    return [t for t in pool if t.id in decided]


async def _match_contract(
    token: str, anchors: list[Trade], demo: set[PydanticObjectId], rules: dict[str, Any]
) -> list[TradeMatchAlert]:
    """Pair `anchors` (all on `token`) with their partners and save the
    alerts. Returns the alerts that are NEW (not ones that only grew)."""
    w = timedelta(seconds=rules["window_sec"])
    pool = await _contract_pool(token, anchors, demo, w)
    pool_ids = {t.id for t in pool}
    judged = [a for a in anchors if a.id in pool_ids]
    if not judged:
        return []

    # Alerts that already hold any of these trades, and which trade is in which.
    alerts: list[TradeMatchAlert] = await TradeMatchAlert.find(
        {"legs.trade_id": {"$in": list(pool_ids)}}
    ).to_list()
    alert_of: dict[PydanticObjectId, set[int]] = defaultdict(set)
    for i, al in enumerate(alerts):
        al.first_at, al.last_at = _aware(al.first_at), _aware(al.last_at)
        for lg in al.legs:
            lg.executed_at = _aware(lg.executed_at)
            alert_of[lg.trade_id].add(i)
    legs = await _legs_for(pool)
    touched: set[int] = set()
    created: set[int] = set()

    def target_for(a: Trade, fresh: list[Trade]) -> int:
        # Join an alert that already holds `a` or a partner while it stays
        # compact (spans at most 2 × window); otherwise start a new one.
        for idx in sorted(alert_of[a.id].union(*(alert_of[b.id] for b in fresh))):
            al = alerts[idx]
            if (
                a.executed_at - al.first_at <= 2 * w
                and al.last_at - a.executed_at <= 2 * w
                and len(al.legs) < MAX_LEGS
            ):
                return idx
        alerts.append(
            TradeMatchAlert(
                token=token,
                symbol=a.instrument.symbol,
                exchange=str(getattr(a.instrument.exchange, "value", a.instrument.exchange) or ""),
                segment=a.instrument.segment or "",
                severity=MatchSeverity.MEDIUM,
                legs=[],
                first_at=a.executed_at,
                last_at=a.executed_at,
                window_sec=rules["window_sec"],
                qty_tolerance_pct=rules["qty_tolerance_pct"],
            )
        )
        created.add(len(alerts) - 1)
        return len(alerts) - 1

    for a in judged:
        # A pair already inside one alert is not reported again.
        fresh = [
            b for b in pool if is_pair(a, b, rules) and not (alert_of[a.id] & alert_of[b.id])
        ]
        if not fresh:
            continue
        idx = target_for(a, fresh)
        al = alerts[idx]
        have = {lg.trade_id for lg in al.legs}
        for t in [a, *fresh]:
            if t.id not in have and len(al.legs) < MAX_LEGS:
                al.legs.append(legs[t.id])
                have.add(t.id)
                alert_of[t.id].add(idx)
        _refresh(al)
        touched.add(idx)

    made: list[TradeMatchAlert] = []
    for idx in sorted(touched):
        al = alerts[idx]
        if al.client_count < 2:
            continue
        await al.save()
        if idx in created:
            made.append(al)
    return made


async def scan_once(now: datetime | None = None) -> int:
    """Judge the trades that have left their window. Returns new alerts made."""
    rules = await get_rules()
    now = now or now_utc()
    w = timedelta(seconds=rules["window_sec"])
    horizon = now - w - timedelta(seconds=SETTLE_SEC)

    cursor = await _get_cursor()
    if cursor is None or not rules["enabled"]:
        # First run (new trades only, from launch) or switched off: start
        # from here, so turning it back on never reports the gap.
        await _set_cursor(horizon, "")
        return 0
    cur_ts, cur_id = cursor
    if horizon <= cur_ts:
        return 0

    anchors = _aware_trades(
        await Trade.find({"executed_at": {"$gte": cur_ts, "$lte": horizon}})
        .sort([("executed_at", 1), ("_id", 1)])
        .limit(BATCH + 50)
        .to_list()
    )
    # Skip what the last scan already judged (same timestamp, lower-or-equal id).
    anchors = [
        a for a in anchors
        if not (a.executed_at == cur_ts and cur_id and str(a.id) <= cur_id)
    ][:BATCH]
    if not anchors:
        await _set_cursor(horizon, "")
        return 0

    demo = await _demo_ids()
    by_token: dict[str, list[Trade]] = defaultdict(list)
    for a in anchors:
        if a.user_id not in demo and _price_positive(a):
            by_token[a.instrument.token].append(a)

    made: list[TradeMatchAlert] = []
    for token, toks in by_token.items():
        made += await _match_contract(token, toks, demo, rules)
    new_alerts = len(made)
    high = sum(1 for al in made if al.severity == MatchSeverity.HIGH)
    first_symbol = made[0].symbol if made else ""

    last = anchors[-1]
    await _set_cursor(last.executed_at, str(last.id))
    if new_alerts:
        logger.info("trade_match_alerts", extra={"new": new_alerts, "high": high})
        # One event per scan, never per pair. No client details on the wire.
        await publish_admin_event(
            "trade_match", {"count": new_alerts, "high": high, "symbol": first_symbol}
        )
    return new_alerts


_running = False


async def trade_match_loop(interval_sec: float = SCAN_INTERVAL_SEC) -> None:
    """Background loop launched from the lifespan (leader only)."""
    global _running
    if _running:
        return
    _running = True
    logger.info("trade_match_loop_started", extra={"interval_sec": interval_sec})
    try:
        while _running:
            try:
                await scan_once()
            except Exception:  # noqa: BLE001 — never let one bad scan stop the loop
                logger.exception("trade_match_scan_failed")
            await asyncio.sleep(interval_sec)
    finally:
        _running = False


def stop_trade_match_loop() -> None:
    global _running
    _running = False


# ── API helpers ───────────────────────────────────────────────────────


def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(str(v))
    except (TypeError, ValueError):
        return None


def serialize(al: TradeMatchAlert) -> dict[str, Any]:
    return {
        "id": str(al.id),
        "token": al.token,
        "symbol": al.symbol,
        "exchange": al.exchange,
        "segment": al.segment,
        "severity": al.severity.value,
        "status": al.status.value,
        "client_count": al.client_count,
        "first_at": al.first_at.isoformat(),
        "last_at": al.last_at.isoformat(),
        "span_sec": al.span_sec,
        "window_sec": al.window_sec,
        "qty_tolerance_pct": al.qty_tolerance_pct,
        "note": al.note,
        "reviewed_by": al.reviewed_by,
        "reviewed_at": al.reviewed_at.isoformat() if al.reviewed_at else None,
        "created_at": al.created_at.isoformat() if getattr(al, "created_at", None) else None,
        "legs": [
            {
                "trade_id": str(lg.trade_id),
                "trade_number": lg.trade_number,
                "user_id": str(lg.user_id),
                "user_code": lg.user_code,
                "user_name": lg.user_name,
                "owner_kind": lg.owner_kind,
                "owner_name": lg.owner_name,
                "action": lg.action,
                "quantity": lg.quantity,
                "price": _f(lg.price),
                "executed_at": lg.executed_at.isoformat(),
                "offset_sec": round((lg.executed_at - al.first_at).total_seconds(), 1),
            }
            for lg in al.legs
        ],
    }


def render_excel(alerts: list[TradeMatchAlert]) -> bytes:
    """One row per leg, grouped by alert, IST times."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Trade matches"
    head = [
        "Alert #", "Severity", "Status", "Symbol", "Exchange", "Clients",
        "Time (IST)", "+ sec", "Client code", "Client name", "Owner",
        "Side", "Qty", "Price", "Trade no.", "Note",
    ]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F2937")
    high_fill = PatternFill("solid", fgColor="FDE2E2")
    for n, al in enumerate(alerts, start=1):
        for lg in al.legs:
            ws.append([
                n,
                al.severity.value,
                al.status.value,
                al.symbol,
                al.exchange,
                al.client_count,
                lg.executed_at.astimezone(IST).strftime("%d-%m-%Y %H:%M:%S"),
                round((lg.executed_at - al.first_at).total_seconds(), 1),
                lg.user_code,
                lg.user_name,
                f"{lg.owner_kind}: {lg.owner_name}".strip(": ") if lg.owner_kind else "",
                lg.action,
                lg.quantity,
                _f(lg.price),
                lg.trade_number,
                al.note or "",
            ])
            if al.severity == MatchSeverity.HIGH:
                for c in ws[ws.max_row][:2]:
                    c.fill = high_fill
    widths = [8, 9, 11, 26, 9, 8, 20, 7, 14, 22, 24, 6, 10, 12, 18, 30]
    for i, wd in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = wd
    ws.freeze_panes = "A2"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


STATUSES = {s.value for s in MatchStatus}
