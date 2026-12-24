"""Trade match detector: different clients, same contract, ±window, similar
quantity → one alert for the super admin. Report-only.

Rules agreed with the client (Dec 2026): exact same contract; within 60 s
before or after; both sides (opposite → HIGH, same → MEDIUM); quantity within
±10%; every client against every other; demo accounts and system closes left
out; new trades only.

Runs the real scan against an in-memory Mongo (mongomock).
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace as Ns

import pytest
from beanie import PydanticObjectId, init_beanie
from bson import Decimal128
from mongomock_motor import AsyncMongoMockClient
from openpyxl import load_workbook

from app.models.order import InstrumentRef, Order
from app.models.platform_setting import PlatformSetting
from app.models.trade import Trade
from app.models.trade_match import TradeMatchAlert
from app.models.user import User
from app.services import trade_match_service as svc

T0 = datetime(2026, 12, 24, 5, 0, 0, tzinfo=UTC)  # 10:30 IST
RULES = dict(svc.DEFAULT_RULES)


# ── Pure rules ─────────────────────────────────────────────────────────


def _t(user, contract="NIFTY24000CE", sec=0.0, qty=75, side="BUY"):
    return Ns(
        user_id=user,
        instrument=Ns(token=contract),
        executed_at=T0 + timedelta(seconds=sec),
        quantity=qty,
        action=Ns(value=side),
    )


def test_pair_needs_two_clients_same_contract_in_window():
    assert svc.is_pair(_t("a"), _t("b", sec=60), RULES)
    assert svc.is_pair(_t("a", sec=60), _t("b"), RULES)  # before OR after
    assert not svc.is_pair(_t("a"), _t("b", sec=61), RULES)
    assert not svc.is_pair(_t("a"), _t("a", sec=5), RULES)  # same client
    assert not svc.is_pair(_t("a"), _t("b", contract="NIFTY24100CE"), RULES)


def test_quantity_within_ten_percent_of_the_larger():
    assert svc.is_pair(_t("a", qty=75), _t("b", qty=80), RULES)
    assert svc.is_pair(_t("a", qty=90), _t("b", qty=100), RULES)
    assert not svc.is_pair(_t("a", qty=89), _t("b", qty=100), RULES)
    assert not svc.is_pair(_t("a", qty=75), _t("b", qty=1500), RULES)


def test_sides_can_each_be_switched_off():
    buy, sell = _t("a", side="BUY"), _t("b", side="SELL")
    assert svc.is_pair(buy, sell, RULES)
    assert not svc.is_pair(buy, sell, {**RULES, "opposite_side": False})
    assert not svc.is_pair(buy, _t("b", side="BUY"), {**RULES, "same_side": False})


def test_severity():
    assert svc.severity_of({"BUY", "SELL"}).value == "HIGH"
    assert svc.severity_of({"BUY"}).value == "MEDIUM"


def test_rules_are_clamped():
    r = svc.clean_rules({"window_sec": 99999, "qty_tolerance_pct": -5, "enabled": 0})
    assert r["window_sec"] == 600
    assert r["qty_tolerance_pct"] == 0
    assert r["enabled"] is False


# ── Full scan ──────────────────────────────────────────────────────────


@pytest.fixture
async def db(monkeypatch):
    # Indexes skipped: mongomock does not honour User's partial unique ones.
    await init_beanie(
        database=AsyncMongoMockClient()[f"trade_match_{PydanticObjectId()}"],
        document_models=[User, Order, Trade, TradeMatchAlert, PlatformSetting],
        skip_indexes=True,
    )
    events: list[dict] = []

    async def fake_publish(event_type, payload=None):
        events.append({"type": event_type, **(payload or {})})

    monkeypatch.setattr(svc, "publish_admin_event", fake_publish)
    svc._rules_cache = None
    return events


_seq = itertools.count(1)


async def _user(code, *, demo=False, broker=None):
    u = User(
        user_code=code,
        email=f"{code}@x.io",
        mobile=f"9{abs(hash(code)) % 10**9:09d}",
        password_hash="x",
        full_name=f"Client {code}",
        is_demo=demo,
        assigned_broker_id=broker.id if broker else None,
    )
    await u.insert()
    return u


async def _trade(
    user, sec, *, side="BUY", qty=75, contract="NIFTY24000CE", reason=None, placed_from="WEB",
    no_order=False, squareoff=None,
):
    n = next(_seq)
    inst = InstrumentRef(
        token=contract, symbol=f"SYM-{contract}", exchange="NFO", segment="NSE_INDEX_OPTION_BUY"
    )
    oid = None
    if not no_order:
        o = Order(
            order_number=f"O{n}",
            user_id=user.id,
            instrument=inst,
            action=side,
            order_type="MARKET",
            product_type="MIS",
            lots=1,
            quantity=qty,
            placed_by=user.id,
            placed_from=placed_from,
            is_squareoff=(reason is not None) if squareoff is None else squareoff,
            close_reason=reason,
        )
        await o.insert()
        oid = o.id
    t = Trade(
        trade_number=f"T{n}",
        order_id=oid,
        user_id=user.id,
        instrument=inst,
        action=side,
        product_type="MIS",
        quantity=qty,
        price=Decimal128("100"),
        executed_at=T0 + timedelta(seconds=sec),
    )
    await t.insert()
    return t


async def _start_and_scan():
    # First scan only places the cursor ("new trades from launch").
    await svc.scan_once(now=T0 - timedelta(seconds=120))
    return await svc.scan_once(now=T0 + timedelta(minutes=10))


async def test_opposite_sides_make_one_high_alert(db):
    broker = await _user("BRK1")
    a, b = await _user("CL1", broker=broker), await _user("CL2")
    await _trade(a, 0, side="BUY")
    await _trade(b, 40, side="SELL", qty=80)

    assert await _start_and_scan() == 1
    [al] = await TradeMatchAlert.find_all().to_list()
    assert al.severity.value == "HIGH"
    assert al.client_count == 2
    assert al.span_sec == 40
    assert {lg.user_code for lg in al.legs} == {"CL1", "CL2"}
    leg = next(lg for lg in al.legs if lg.user_code == "CL1")
    assert (leg.owner_kind, leg.owner_name) == ("Broker", "Client BRK1")
    assert db == [{"type": "trade_match", "count": 1, "high": 1, "symbol": "SYM-NIFTY24000CE"}]


async def test_three_clients_one_alert_not_three(db):
    a, b, c = await _user("A"), await _user("B"), await _user("C")
    await _trade(a, 0)
    await _trade(b, 10)
    await _trade(c, 20)

    assert await _start_and_scan() == 1
    [al] = await TradeMatchAlert.find_all().to_list()
    assert al.severity.value == "MEDIUM"
    assert al.client_count == 3
    assert len(al.legs) == 3


async def test_no_alert_outside_window_or_size_or_contract(db):
    a, b, c, d = await _user("A"), await _user("B"), await _user("C"), await _user("D")
    await _trade(a, 0)
    await _trade(b, 61)  # 61 s later
    await _trade(c, 130, qty=1500)  # far bigger
    await _trade(d, 140, contract="NIFTY24100CE")  # other strike

    assert await _start_and_scan() == 0
    assert await TradeMatchAlert.find_all().count() == 0


async def test_demo_and_system_closes_are_left_out(db):
    a, demo, b, c, d = (
        await _user("A"), await _user("DEMO", demo=True), await _user("B"), await _user("C"), await _user("D")
    )
    await _trade(a, 0)
    await _trade(demo, 5)  # demo account
    await _trade(b, 10, reason="STOP_OUT")  # risk enforcer stop-out
    await _trade(c, 15, placed_from="ADMIN")  # admin placed on the client's behalf
    await _trade(d, 20, no_order=True)  # expiry settlement: no order at all

    assert await _start_and_scan() == 0


async def test_stop_loss_hit_counts_as_the_clients_own(db):
    a, b = await _user("A"), await _user("B")
    # The risk enforcer fires it, but the level was the client's.
    await _trade(a, 0, side="SELL", reason="SL_HIT", placed_from="RISK_ENFORCER")
    await _trade(b, 30, side="SELL")
    assert await _start_and_scan() == 1


async def test_the_exit_button_counts_as_the_clients_own(db):
    # The website's Exit sends a square-off from WEB with no stamped reason;
    # the Orders monitor reads that as "AUTO". On 24 Dec 2026 that was most
    # of the real closes, and leaving them out hid real matches.
    a, b = await _user("A"), await _user("B")
    await _trade(a, 0, side="SELL", squareoff=True)
    await _trade(b, 1, side="SELL", squareoff=True)
    assert await _start_and_scan() == 1


async def test_carry_square_off_and_kill_switch_are_left_out(db):
    a, b, c = await _user("A"), await _user("B"), await _user("C")
    await _trade(a, 0, side="SELL", squareoff=True, placed_from="INTRADAY_ROLLOVER")
    await _trade(b, 1, side="SELL", squareoff=True, placed_from="ADMIN_KILL_SWITCH")
    await _trade(c, 2, side="SELL", squareoff=True, placed_from="OVERNIGHT_DISABLED_CLOSE")
    assert await _start_and_scan() == 0


async def test_trades_before_launch_are_not_scanned(db):
    a, b = await _user("A"), await _user("B")
    await _trade(a, 0)
    await _trade(b, 5)
    # Launch long after these trades: the first scan only places the cursor.
    assert await svc.scan_once(now=T0 + timedelta(hours=1)) == 0
    assert await svc.scan_once(now=T0 + timedelta(hours=1, minutes=5)) == 0
    assert await TradeMatchAlert.find_all().count() == 0


async def test_a_pair_is_reported_once_across_scans(db):
    a, b = await _user("A"), await _user("B")
    await _trade(a, 0)
    await _trade(b, 30)
    await svc.scan_once(now=T0 - timedelta(seconds=120))
    # Scan when only the first trade has left its window, then later.
    assert await svc.scan_once(now=T0 + timedelta(seconds=70)) == 1
    assert await svc.scan_once(now=T0 + timedelta(minutes=5)) == 0
    [al] = await TradeMatchAlert.find_all().to_list()
    assert al.client_count == 2


async def test_late_partner_joins_the_existing_alert(db):
    a, b, c = await _user("A"), await _user("B"), await _user("C")
    await _trade(a, 0)
    await _trade(b, 30)
    await svc.scan_once(now=T0 - timedelta(seconds=120))
    assert await svc.scan_once(now=T0 + timedelta(seconds=100)) == 1
    await _trade(c, 50)  # in window of both; judged on a later scan
    assert await svc.scan_once(now=T0 + timedelta(minutes=5)) == 0
    [al] = await TradeMatchAlert.find_all().to_list()
    assert al.client_count == 3


async def test_switched_off_reports_nothing(db):
    await svc.save_rules({"enabled": False})
    a, b = await _user("A"), await _user("B")
    await _trade(a, 0)
    await _trade(b, 5)
    assert await _start_and_scan() == 0


async def test_window_setting_is_used(db):
    await svc.save_rules({"window_sec": 10})
    a, b = await _user("A"), await _user("B")
    await _trade(a, 0)
    await _trade(b, 30)
    assert await _start_and_scan() == 0


async def test_excel_export_has_a_row_per_leg(db):
    a, b = await _user("A"), await _user("B")
    await _trade(a, 0)
    await _trade(b, 5, side="SELL")
    await _start_and_scan()
    data = svc.render_excel(await TradeMatchAlert.find_all().to_list())
    ws =load_workbook(BytesIO(data)).active
    assert ws.max_row == 3  # header + 2 legs
    assert ws.cell(row=2, column=2).value == "HIGH"
