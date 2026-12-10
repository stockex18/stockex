"""Games commission skips a Type 1 admin ("Office admin", `no_self_brokerage`).

Client request, 10 Dec 2026: a Type 1 admin has no role in game commission,
yet the House / Games P&L page showed commission held for one. The games
split only read `receives_hierarchy_brokerage` (on for everyone) and never
the admin's type. Now the Type 1 admin's share stays in the house, the same
as their trading brokerage; brokers and sub-brokers under them are unchanged.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.games import hierarchy, wallet_service


def _user(code, **kw):
    return SimpleNamespace(id=code, user_code=code, is_demo=False, **kw)


def _cfg():
    return SimpleNamespace(
        # % of winning (distribute_profit_split)
        sub_broker_profit_pct=0.0, broker_profit_pct=2.0, admin_profit_pct=3.0,
        # win brokerage (distribute_win_brokerage)
        profit_sub_broker_percent=0.0, profit_broker_percent=20.0, profit_admin_percent=30.0,
        profit_user_percent=0.0,
        # gross prize (distribute_gross_hierarchy)
        gross_prize_sub_broker_percent=0.0, gross_prize_broker_percent=1.0, gross_prize_admin_percent=2.0,
        sub_broker_share_to_broker=True,
    )


@pytest.fixture
def money(monkeypatch):
    """Record every house move and every held-wallet credit."""
    rec = SimpleNamespace(house=[], credited=[])

    async def house_settle(amount, **kw):
        rec.house.append(Decimal(str(amount)))

    async def credit_admin_temp(uid, amount, **kw):
        rec.credited.append((uid, Decimal(str(amount))))

    async def bump(*a, **k):
        return None

    monkeypatch.setattr(wallet_service, "house_settle", house_settle)
    monkeypatch.setattr(wallet_service, "credit_admin_temp", credit_admin_temp)
    monkeypatch.setattr(hierarchy, "_bump_earnings", bump)
    return rec


def _chain(monkeypatch, *, admin=None, broker=None, sub_broker=None):
    async def resolve(_user):
        return {"sub_broker": sub_broker, "broker": broker, "admin": admin}

    monkeypatch.setattr(hierarchy, "_resolve_chain", resolve)


def _run(c):
    return asyncio.run(c)


PLAYER = _user("CL1")


def test_a_type1_admin_gets_no_games_commission(money, monkeypatch):
    _chain(monkeypatch, admin=_user("ADM1", no_self_brokerage=True))
    _run(hierarchy.distribute_profit_split(PLAYER, 1000, "updown", _cfg()))
    assert money.credited == []
    assert money.house == []  # nothing left the house


def test_a_normal_admin_is_still_paid(money, monkeypatch):
    _chain(monkeypatch, admin=_user("ADM5", no_self_brokerage=False))
    _run(hierarchy.distribute_profit_split(PLAYER, 1000, "updown", _cfg()))
    # No broker: the broker's 2% rolls up to the admin -> 3% + 2% = 5% of 1000.
    assert money.credited == [("ADM5", Decimal("50.00"))]
    assert money.house == [Decimal("-50.00")]


def test_brokers_under_a_type1_admin_keep_their_share(money, monkeypatch):
    _chain(
        monkeypatch,
        admin=_user("ADM1", no_self_brokerage=True),
        broker=_user("BR1"),
    )
    _run(hierarchy.distribute_profit_split(PLAYER, 1000, "updown", _cfg()))
    assert money.credited == [("BR1", Decimal("20.00"))]
    assert money.house == [Decimal("-20.00")]


def test_the_flag_only_matters_on_the_admin(money, monkeypatch):
    """`no_self_brokerage` is an admin setting; a broker carrying it is paid."""
    _chain(monkeypatch, broker=_user("BR1", no_self_brokerage=True))
    _run(hierarchy.distribute_profit_split(PLAYER, 1000, "updown", _cfg()))
    # No admin on the chain: the admin's 3% stays with the super-admin.
    assert money.credited == [("BR1", Decimal("20.00"))]


@pytest.mark.parametrize(
    ("fn", "amount"),
    [
        (hierarchy.distribute_win_brokerage, 100),
        (hierarchy.distribute_gross_hierarchy, 1000),
    ],
)
def test_every_games_split_skips_a_type1_admin(money, monkeypatch, fn, amount):
    _chain(monkeypatch, admin=_user("ADM1", no_self_brokerage=True))
    _run(fn(PLAYER, amount, "jackpot", _cfg()))
    assert money.credited == []
    assert money.house == []


def test_a_reversal_does_not_claw_from_a_type1_admin(money, monkeypatch):
    """Nothing was paid to them, so nothing is pulled back into the house."""
    _chain(monkeypatch, admin=_user("ADM1", no_self_brokerage=True))
    _run(hierarchy.reverse_profit_split(PLAYER, 1000, "updown", _cfg()))
    assert money.house == []


def test_the_switched_off_flag_still_diverts(money, monkeypatch):
    _chain(
        monkeypatch,
        admin=_user("ADM5", no_self_brokerage=False, receives_hierarchy_brokerage=False),
    )
    _run(hierarchy.distribute_profit_split(PLAYER, 1000, "updown", _cfg()))
    assert money.credited == []
