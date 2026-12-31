"""Dashboard "today" cards: the IST day, and the admin's own brokerage share.

31 Dec 2026, broker Rajesh (one client, Surinder): at 12:45 IST the card read
20.2 Cr turnover and 40,444 revenue. Both were the LAST 24 HOURS (129 of the
155 fills were from 30 Dec), and "revenue" was the whole brokerage the client
paid — the super admin keeps 800 of every 2,000 per Cr. Today alone was
3.04 Cr and 6,088 collected, of which Rajesh earned 3,653.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId
from bson import Decimal128

from app.api.v1.admin import dashboard as mod
from app.utils.time_utils import IST


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def count(self):
        return len(self._rows)

    async def to_list(self):
        return self._rows


class _Model:
    """Stands in for a Beanie model: records every query, returns fixed rows."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.queries: list[dict] = []

    def find(self, query):
        self.queries.append(query)
        return _Cursor(self.rows)


ADMIN = SimpleNamespace(id=PydanticObjectId())
CLIENT = PydanticObjectId()


def _trade(value, brokerage):
    return SimpleNamespace(value=Decimal128(value), brokerage=Decimal128(brokerage))


@pytest.fixture
def dash(monkeypatch):
    trades = _Model([_trade("15222370.00", "3044.47"), _trade("15218590.00", "3043.73")])

    async def scope(admin):
        return [CLIENT]

    async def pool(admin):
        return {}

    async def ok():
        return True

    async def earned(admin_id, since):
        earned.args = (admin_id, since)
        return 3652.94

    for name in ("User", "DepositRequest", "WithdrawalRequest", "Position", "Order", "Wallet", "Holding"):
        monkeypatch.setattr(mod, name, _Model())
    monkeypatch.setattr(mod, "Trade", trades)
    monkeypatch.setattr(mod, "scoped_user_ids", scope)
    monkeypatch.setattr(mod, "scoped_user_filter", pool)
    monkeypatch.setattr(mod, "db_health", ok)
    monkeypatch.setattr(mod, "redis_health", ok)
    monkeypatch.setattr(mod, "_brokerage_earned", earned)
    return SimpleNamespace(trades=trades, earned=earned)


def _stats():
    return asyncio.run(mod.stats(ADMIN)).data["trading"]


def test_today_starts_at_midnight_ist(dash):
    _stats()
    since = dash.trades.queries[0]["executed_at"]["$gte"]
    local = since.astimezone(IST)
    assert (local.hour, local.minute, local.second) == (0, 0, 0)
    assert local.date() == datetime.now(IST).date()


def test_collected_and_earned_are_separate(dash):
    t = _stats()
    assert t["today_volume"] == 30440960.00
    assert t["today_revenue"] == 6088.20  # what the client paid
    assert t["today_earnings"] == 3652.94  # what this broker keeps
    admin_id, since = dash.earned.args
    assert admin_id == ADMIN.id
    assert since.astimezone(IST).hour == 0


def test_earnings_sum_signed_brokerage_entries_on_own_wallet(monkeypatch):
    seen = {}

    class _Coll:
        def aggregate(self, pipeline):
            seen["pipeline"] = pipeline

            async def gen():
                yield {"_id": None, "total": Decimal128(Decimal("3652.94"))}

            return gen()

    monkeypatch.setattr(mod.WalletTransaction, "get_motor_collection", classmethod(lambda cls: _Coll()))
    since = datetime(2026, 12, 31, tzinfo=IST)
    assert asyncio.run(mod._brokerage_earned(ADMIN.id, since)) == 3652.94
    match = seen["pipeline"][0]["$match"]
    assert match["user_id"] == ADMIN.id
    assert match["created_at"] == {"$gte": since}
    assert set(match["transaction_type"]["$in"]) == {
        "ADMIN_BOOK_BROKERAGE", "SA_BROKERAGE_SHARE", "BROKER_CASCADE_BROKERAGE", "PATTI_BROKERAGE",
    }


def test_no_brokerage_entries_means_zero(monkeypatch):
    class _Coll:
        def aggregate(self, pipeline):
            async def gen():
                return
                yield

            return gen()

    monkeypatch.setattr(mod.WalletTransaction, "get_motor_collection", classmethod(lambda cls: _Coll()))
    assert asyncio.run(mod._brokerage_earned(ADMIN.id, datetime(2026, 12, 31, tzinfo=IST))) == 0.0
