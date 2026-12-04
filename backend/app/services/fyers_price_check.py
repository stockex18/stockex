"""Order price check: Zerodha vs Fyers, at the moment a MARKET order is placed
or a resting LIMIT / SL-M order is filled.

Added at the client's request and suggestion (Nov 2026): check
every order's price against Fyers when it is placed and report mismatches to
the super admin, without blocking any order.

Flow (see `order_service.place_order`):

  1. `start()` right after the order passes validation. It schedules a
     background task that, at the same instant, snapshots our Zerodha quote
     and asks Fyers for the same contract. The order does NOT wait for it.
  2. The order fills exactly as before.
  3. `finish()` (fire-and-forget) waits for that snapshot, applies the rule,
     saves a `FyersPriceCheck` row, and on a mismatch tells the super admin.

Nothing here can reject, delay or alter an order. If Fyers is down, slow or
not connected the row says NOT_CHECKED and trading carries on.

Compared price: the price the order ACTUALLY FILLED at, before any broker
spread markup (`Trade.market_price`; a broker's own markup moves the fill on
purpose and is not a wrong feed price). It used to be a separate read of our
Zerodha quote taken in the background, a few milliseconds after the fill; on
a fast contract the quote can move in that gap, so an order filled exactly on
Fyers' price was flagged (GOLDTEN26NOVFUT, 12 Nov: filled 136,514 = Fyers
ask, background read 136,515 -> false MISMATCH). That background read is
still used, and still saved, when there is no fill price to judge: an SL/TP
exit (fills at the user's exact trigger, by design) or a trade from before
`market_price` existed.

LIMIT / SL-M orders (`matching_engine.trigger_pending_orders`) are snapshotted
the moment the poller fills them. They fill at the user's own level, so they
are judged by `level_reached` — did Fyers show the market getting there — not
by the bid–ask rule.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bson import Decimal128

from app.core.redis_client import get_redis
from app.models.fyers_price_check import FyersPriceCheck, PriceCheckStatus
from app.services import fyers_service, fyers_symbol_map, market_data_service
from app.services.admin_events import publish_admin_event
from app.utils.decimal_utils import to_decimal
from app.utils.time_utils import now_utc

logger = logging.getLogger(__name__)

# ── The rule ──────────────────────────────────────────────────────────
#: A BUY is judged against Fyers' ASK and a SELL against Fyers' BID: any
#: difference, either way, is a MISMATCH — no allowance (client request,
#: 26 Nov 2026; it used to pass anything inside the bid–ask range). With no
#: allowance the contract's tick size is not used, which also takes the
#: wrongly stored ticks — e.g. 0.05 on NIFTY / BANKNIFTY futures — out of
#: the verdict.


def is_mismatch(
    compared: Decimal,
    *,
    action: str,
    fyers_bid: Decimal | None,
    fyers_ask: Decimal | None,
    fyers_ltp: Decimal | None,
) -> tuple[bool, Decimal] | None:
    """Does `compared` differ from Fyers' price on the order's side?

    A BUY is held to Fyers' ask, a SELL to its bid. Returns (mismatch, how
    far off; 0 when equal), or None when Fyers gave no usable price. When
    Fyers has no price on that side (a thin contract) its LTP stands in.

    This is the ONLY place the rule lives. To change what counts as a
    mismatch, change this function (stored rows keep the raw Fyers prices,
    so old checks can be re-judged).
    """
    side = fyers_ask if action == "BUY" else fyers_bid
    target = side or fyers_ltp
    if not target:
        return None
    diff = abs(compared - target)
    return diff > 0, diff


def level_reached(
    order_type: str,
    action: str,
    level: Decimal,
    *,
    fyers_ltp: Decimal | None,
    fyers_bid: Decimal | None,
    fyers_ask: Decimal | None,
    fyers_high: Decimal | None = None,
    fyers_low: Decimal | None = None,
    ref_high: Decimal | None = None,
    ref_low: Decimal | None = None,
) -> tuple[bool, Decimal, str] | None:
    """Did Fyers show the market reaching a resting LIMIT / SL-M level?

    Returns (reached, how far Fyers' price still was from the level — 0 when
    reached, how: "now" / "earlier" / ""), or None when Fyers gave no price.

    A LIMIT or SL-M fills AT the user's level, so "is the fill inside Fyers'
    bid–ask" says nothing. The question is whether the market got there:

      downward level (BUY LIMIT, SELL SL-M): Fyers LTP or ask at/below it
      upward   level (SELL LIMIT, BUY SL-M): Fyers LTP or bid at/above it

    Or EARLIER, between two reads: Fyers' day low / high went through the
    level. That only counts when the level was beyond the order's own
    placement watermark (`ref_low` / `ref_high`), the same guard the fill
    rule uses — otherwise an extreme printed hours before the order existed
    would excuse a fill against a price the market had left. With no
    watermark (older orders) any day extreme counts.

    The ONLY place this rule lives; rows keep the raw Fyers prices so old
    checks can be judged again if it changes.
    """
    down = (order_type == "LIMIT") == (action == "BUY")
    now = [p for p in ((fyers_ltp, fyers_ask) if down else (fyers_ltp, fyers_bid)) if p]
    if not now:
        return None
    if down:
        best = min(now)
        if best <= level:
            return True, Decimal(0), "now"
        if fyers_low and fyers_low <= level and (ref_low is None or level < ref_low):
            return True, Decimal(0), "earlier"
        return False, best - level, ""
    best = max(now)
    if best >= level:
        return True, Decimal(0), "now"
    if fyers_high and fyers_high >= level and (ref_high is None or level > ref_high):
        return True, Decimal(0), "earlier"
    return False, level - best, ""


# ── Fyers quote sharing ───────────────────────────────────────────────
#: Orders on the same contract within this window share ONE Fyers call —
#: twenty users buying the same NIFTY option in one second cost one request.
_SHARE_WINDOW_SEC = 0.5
_inflight: dict[str, tuple[float, asyncio.Task[fyers_service.FyersQuote]]] = {}

#: Fyers data-API limits are per app, shared by every worker, so they are
#: counted in Redis. The client's Fyers account is on the FREE (Standard)
#: plan: 5 requests/second, 50/minute, 5,000/day. We stay just under the
#: second and minute limits; past the daily one Fyers refuses and the check
#: is recorded NOT_CHECKED like any other Fyers error.
#: On FYERS PRIME (10/second, 500/minute) raise these to 9 and 450.
#: A check over our cap is recorded NOT_CHECKED, not queued — a late answer
#: no longer describes the moment of placement.
_RATE_KEY_SEC = "fyers:quote_rate"
_RATE_KEY_MIN = "fyers:quote_rate_min"
_RATE_PER_SEC = 4
_RATE_PER_MIN = 45


#: Both windows are checked and charged in ONE atomic step: a request is
#: recorded only when both allow it, so calls the per-second cap refuses do
#: not use up the minute. Each request gets a unique id — two requests in the
#: same millisecond are two requests. (The shared `sliding_window_check`
#: helper names entries "<ms>:<math.random()>", and Redis seeds Lua's
#: math.random the same on every call, so same-millisecond requests collapsed
#: into one and the cap let extra through.)
_RATE_LUA = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[2], 0, now - 60000)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then return 0 end
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[4]) then return 0 end
redis.call('ZADD', KEYS[1], now, ARGV[2])
redis.call('ZADD', KEYS[2], now, ARGV[2])
redis.call('PEXPIRE', KEYS[1], 2000)
redis.call('PEXPIRE', KEYS[2], 61000)
return 1
"""


async def _reserve_slot(now_ms: int, request_id: str) -> bool:
    res = await get_redis().eval(  # type: ignore[no-untyped-call]
        _RATE_LUA, 2, _RATE_KEY_SEC, _RATE_KEY_MIN,
        now_ms, request_id, _RATE_PER_SEC, _RATE_PER_MIN,
    )
    return bool(int(res))


async def _rate_ok() -> bool:
    try:
        return await _reserve_slot(int(time.time() * 1000), uuid.uuid4().hex)
    except Exception:  # noqa: BLE001 — Redis trouble shouldn't turn every check off
        return True


async def _rate_limited_quote(fyers_symbol: str) -> fyers_service.FyersQuote:
    if not await _rate_ok():
        raise fyers_service.FyersUnavailableError("Fyers rate limit (check skipped)")
    return await fyers_service.get_quote(fyers_symbol)


def _retrieve(t: asyncio.Task[Any]) -> None:
    # Every waiter may have been cancelled (their orders failed); read the
    # error anyway so asyncio doesn't warn "exception was never retrieved".
    if not t.cancelled():
        t.exception()


async def _shared_quote(fyers_symbol: str) -> fyers_service.FyersQuote:
    # Look up and register the in-flight call with NO await in between, so
    # concurrent orders on the same contract all find the same task. (The
    # rate-limit check used to sit between the lookup and the registration;
    # every order awaited it, none had registered yet, and a burst of 15
    # orders on one contract made 8 Fyers calls instead of 1.) The rate check
    # now runs inside the shared task, once per Fyers call.
    now = time.monotonic()
    hit = _inflight.get(fyers_symbol)
    if hit is None or (now - hit[0]) >= _SHARE_WINDOW_SEC:
        task = asyncio.create_task(_rate_limited_quote(fyers_symbol))
        task.add_done_callback(_retrieve)
        hit = (now, task)
        _inflight[fyers_symbol] = hit
        if len(_inflight) > 500:
            for k in [k for k, (ts, _) in _inflight.items() if now - ts > _SHARE_WINDOW_SEC]:
                _inflight.pop(k, None)
    return await asyncio.shield(hit[1])


# ── Snapshot at placement ─────────────────────────────────────────────
@dataclass
class _Snapshot:
    zerodha: dict[str, Any]
    fyers_symbol: str | None
    fyers: fyers_service.FyersQuote | None
    note: str | None
    latency_ms: int | None


async def _fyers_side(exchange: str, token: str) -> tuple[str | None, Any, str | None, int | None]:
    """(fyers_symbol, quote, reason-if-none, latency_ms).

    Never raises: an unexpected error is turned into a reason, so the order
    still gets a NOT_CHECKED row instead of silently having none.
    """
    try:
        sym, reason = await fyers_symbol_map.lookup(exchange, token)
    except Exception as e:  # noqa: BLE001
        logger.exception("fyers_check_symbol_lookup_failed token=%s", token)
        return None, None, f"Symbol lookup failed: {type(e).__name__}", None
    if not sym:
        return None, None, reason, None
    t0 = time.perf_counter()
    try:
        q = await _shared_quote(sym)
    except fyers_service.FyersUnavailableError as e:
        return sym, None, str(e), int((time.perf_counter() - t0) * 1000)
    except Exception as e:  # noqa: BLE001
        logger.exception("fyers_check_quote_failed symbol=%s", sym)
        return sym, None, f"Check error: {type(e).__name__}", int((time.perf_counter() - t0) * 1000)
    return sym, q, None, int((time.perf_counter() - t0) * 1000)


async def _zerodha_side(token: str) -> dict[str, Any]:
    try:
        return await market_data_service.get_quote(token) or {}
    except Exception:  # noqa: BLE001
        logger.warning("fyers_check_zerodha_quote_failed token=%s", token, exc_info=True)
        return {}


async def _snapshot(exchange: str, token: str) -> _Snapshot | None:
    row = await fyers_service.get_settings()
    if not row.enabled:
        return None
    (sym, q, reason, ms), zq = await asyncio.gather(
        _fyers_side(exchange, token), _zerodha_side(token)
    )
    if sym is None and reason is None:
        return None  # not a contract Fyers covers — no row at all
    return _Snapshot(zerodha=zq, fyers_symbol=sym, fyers=q, note=reason, latency_ms=ms)


def _log_snapshot_error(t: asyncio.Task[Any]) -> None:
    if not t.cancelled() and t.exception() is not None:
        logger.warning("fyers_check_snapshot_failed: %r", t.exception())


def start(instrument: Any) -> asyncio.Task[_Snapshot | None] | None:
    """Kick off the placement-time snapshot. Never raises, never awaits —
    the caller's order path is not slowed by a single round-trip."""
    try:
        exchange = str(getattr(instrument.exchange, "value", instrument.exchange) or "")
        token = str(instrument.token)
        if fyers_symbol_map.map_field(exchange, token) is None:
            return None  # crypto / forex / Infoway / index: Fyers has no price
        task = asyncio.create_task(_snapshot(exchange, token))
        # Retrieve any error even when nobody awaits the task (order failed
        # and `cancel()` came too late), so it is logged, not warned about.
        task.add_done_callback(_log_snapshot_error)
        return task
    except Exception:  # noqa: BLE001
        logger.exception("fyers_check_start_failed")
        return None


def cancel(task: asyncio.Task[Any] | None) -> None:
    """The order didn't fill — nothing to compare."""
    if task is not None and not task.done():
        task.cancel()


# ── Judge + record ────────────────────────────────────────────────────
def _d128(v: Decimal | None) -> Decimal128 | None:
    return Decimal128(str(v)) if v is not None else None


def _pos(v: Any) -> Decimal | None:
    try:
        d = to_decimal(v)
    except Exception:  # noqa: BLE001
        return None
    return d if d > 0 else None


def _judge_resting(
    order: Any, order_type: str, action: str, level: Decimal | None, q: fyers_service.FyersQuote
) -> tuple[PriceCheckStatus, str | None, Decimal | None]:
    """(status, note, gap) for a LIMIT / SL-M fill — see `level_reached`."""
    if level is None:
        return PriceCheckStatus.NOT_CHECKED, "Order has no limit / trigger price", None
    reached = level_reached(
        order_type, action, level,
        fyers_ltp=q.ltp, fyers_bid=q.bid, fyers_ask=q.ask,
        fyers_high=q.high, fyers_low=q.low,
        ref_high=_pos(getattr(order, "range_ref_high", None)),
        ref_low=_pos(getattr(order, "range_ref_low", None)),
    )
    if reached is None:
        return PriceCheckStatus.NOT_CHECKED, "Fyers returned no price", None
    ok, gap, how = reached
    down = (order_type == "LIMIT") == (action == "BUY")
    extreme = f"day low {q.low}" if down else f"day high {q.high}"
    if how == "earlier":
        return PriceCheckStatus.OK, f"Reached earlier: Fyers {extreme}", gap
    if ok:
        return PriceCheckStatus.OK, None, gap
    word = "limit" if order_type == "LIMIT" else "trigger"
    return PriceCheckStatus.MISMATCH, f"Fyers never reached the {word} {level} (LTP {q.ltp}, {extreme})", gap


async def finish(task: asyncio.Task[_Snapshot | None] | None, *, order: Any, trade: Any, user: Any) -> None:
    """Wait for the snapshot, judge it, save the row, alert on a mismatch.
    Run via `fire_and_forget` after the fill."""
    if task is None:
        return
    try:
        snap = await task
    except asyncio.CancelledError:
        return
    except Exception as e:  # noqa: BLE001
        # Anything that slipped past the per-side guards: still record the
        # order as NOT_CHECKED, so a market order never silently has no row.
        logger.exception("fyers_check_snapshot_failed order=%s", getattr(order, "id", None))
        snap = _Snapshot(zerodha={}, fyers_symbol=None, fyers=None,
                         note=f"Check failed: {type(e).__name__}", latency_ms=None)
    if snap is None:
        return

    action = str(getattr(order.action, "value", order.action))
    order_type = str(getattr(getattr(order, "order_type", None), "value", None)
                     or getattr(order, "order_type", None) or "MARKET")
    inst = order.instrument
    tick = _pos(getattr(inst, "tick_size", None)) or Decimal("0.05")

    z_ltp = _pos(snap.zerodha.get("ltp"))
    z_bid = _pos(snap.zerodha.get("bid"))
    z_ask = _pos(snap.zerodha.get("ask"))
    q = snap.fyers
    status = PriceCheckStatus.NOT_CHECKED
    note = snap.note
    diff: Decimal | None = None
    level: Decimal | None = None

    if order_type in ("LIMIT", "SL_M"):
        # A resting order, filled by the pending-order poller at its own level.
        level = _pos(getattr(order, "price" if order_type == "LIMIT" else "trigger_price", None))
        compared = level
        if q is not None and note is None:
            status, note, diff = _judge_resting(order, order_type, action, level, q)
    else:
        exact_close = str(getattr(order, "close_reason", "") or "") in ("SL_HIT", "TP_HIT")
        filled_at = None
        if trade is not None and not exact_close:
            filled_at = _pos(getattr(trade, "market_price", None)) or _pos(getattr(trade, "price", None))
        compared = filled_at or (z_ask if action == "BUY" else z_bid) or z_ltp
        if q is not None and note is None:
            if compared is None:
                note = "No Zerodha price at placement"
            else:
                verdict = is_mismatch(
                    compared, action=action,
                    fyers_bid=q.bid, fyers_ask=q.ask, fyers_ltp=q.ltp,
                )
                if verdict is None:
                    note = "Fyers returned no price"
                else:
                    bad, diff = verdict
                    # A market fill on the broker's side of Fyers (higher BUY,
                    # lower SELL) is the fill rule, not a fault (operator,
                    # 4 Dec). Further off than the engine trusts Fyers stays red.
                    if bad and filled_at is not None:
                        from app.services.matching_engine import FYERS_MAX_GAP

                        side = (q.ask if action == "BUY" else q.bid) or q.ltp
                        if side and diff <= side * FYERS_MAX_GAP and (
                            compared > side if action == "BUY" else compared < side
                        ):
                            bad, note = False, f"Broker favour (Fyers {side})"
                    status = PriceCheckStatus.MISMATCH if bad else PriceCheckStatus.OK

    if user is None:
        # The pending-order poller has the order, not the user.
        try:
            from app.models.user import User

            user = await User.get(order.user_id)
        except Exception:  # noqa: BLE001 — the row is still worth saving
            user = None

    fill = _pos(getattr(trade, "price", None)) if trade is not None else None
    row = FyersPriceCheck(
        order_id=order.id,
        order_number=str(getattr(order, "order_number", "") or ""),
        trade_id=getattr(trade, "id", None),
        user_id=order.user_id,
        user_code=str(getattr(user, "user_code", "") or ""),
        user_name=str(getattr(user, "full_name", "") or ""),
        token=str(inst.token),
        symbol=str(inst.symbol),
        exchange=str(getattr(inst.exchange, "value", inst.exchange)),
        fyers_symbol=snap.fyers_symbol,
        action=action,
        order_type=order_type,
        quantity=float(getattr(order, "quantity", 0) or 0),
        tick_size=_d128(tick),
        zerodha_ltp=_d128(z_ltp),
        zerodha_bid=_d128(z_bid),
        zerodha_ask=_d128(z_ask),
        compared_price=_d128(compared),
        fill_price=_d128(fill),
        level_price=_d128(level),
        fyers_ltp=_d128(q.ltp if q else None),
        fyers_bid=_d128(q.bid if q else None),
        fyers_ask=_d128(q.ask if q else None),
        fyers_high=_d128(q.high if q else None),
        fyers_low=_d128(q.low if q else None),
        difference=_d128(diff),
        status=status,
        note=note,
        fyers_latency_ms=snap.latency_ms,
        placed_at=getattr(order, "created_at", None) or now_utc(),
    )
    await row.insert()

    if status == PriceCheckStatus.MISMATCH:
        logger.warning(
            "fyers_price_mismatch order=%s symbol=%s %s ours=%s fyers=%s/%s",
            row.order_number, row.symbol, action, compared, q.bid if q else None, q.ask if q else None,
        )
        # Every admin socket receives admin:events, so the payload carries no
        # user details — the super-admin page fetches those itself.
        await publish_admin_event(
            "price_mismatch",
            {"check_id": str(row.id), "symbol": row.symbol, "action": action},
        )


# ── Reads for the admin page ──────────────────────────────────────────
def _num(v: Any) -> float | None:
    # Output boundary: Decimal128 → float for JSON only.
    if v is None:
        return None
    try:
        return float(v.to_decimal() if isinstance(v, Decimal128) else v)
    except Exception:  # noqa: BLE001
        return None


def serialize(r: FyersPriceCheck) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "order_id": str(r.order_id),
        "order_number": r.order_number,
        "user_id": str(r.user_id),
        "user_code": r.user_code,
        "user_name": r.user_name,
        "symbol": r.symbol,
        "exchange": r.exchange,
        "fyers_symbol": r.fyers_symbol,
        "action": r.action,
        "order_type": r.order_type,
        "quantity": r.quantity,
        "tick_size": _num(r.tick_size),
        "zerodha_ltp": _num(r.zerodha_ltp),
        "zerodha_bid": _num(r.zerodha_bid),
        "zerodha_ask": _num(r.zerodha_ask),
        "compared_price": _num(r.compared_price),
        "fill_price": _num(r.fill_price),
        "level_price": _num(r.level_price),
        "fyers_ltp": _num(r.fyers_ltp),
        "fyers_bid": _num(r.fyers_bid),
        "fyers_ask": _num(r.fyers_ask),
        "fyers_high": _num(r.fyers_high),
        "fyers_low": _num(r.fyers_low),
        "difference": _num(r.difference),
        "status": r.status.value,
        "note": r.note,
        "fyers_latency_ms": r.fyers_latency_ms,
        "placed_at": r.placed_at,
    }
