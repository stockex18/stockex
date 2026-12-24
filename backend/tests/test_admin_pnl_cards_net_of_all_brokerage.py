"""The admin / broker Positions page's "This Week's Net P&L" card takes off
the brokerage of BOTH legs of a trade.

Trade.pnl_inr (closing fill) is net of that fill's own brokerage only; the
opening fill's brokerage sits on a trade with no pnl_inr. The card used to sum
pnl_inr alone, so it left the opening brokerage out and showed a smaller loss
than the Accounts page (client report: card −47,946.61, Accounts −65,342.90).

The database and the price feed are replaced with fakes; no Mongo / Redis.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace as Ns

import pytest

from app.api.v1.admin import trading


class _Query:
    def __init__(self, rows):
        self._rows = rows

    async def to_list(self):
        return self._rows


def _trade(pnl_inr, brokerage, executed_at):
    return Ns(
        pnl_inr=None if pnl_inr is None else str(pnl_inr),
        brokerage=str(brokerage),
        total_charges=str(brokerage),
        executed_at=executed_at,
    )


@pytest.fixture
def fake_db(monkeypatch):
    now = datetime.now(UTC)
    trades = [
        # Loss round trip: raw −1000, open brokerage 50, close brokerage 60.
        _trade(None, 50, now),
        _trade(-1060, 60, now),  # pnl_inr = −1000 − 60
        # Opening fill of a position still open: its brokerage is paid now.
        _trade(None, 25, now),
    ]

    def fake_trade_find(query):
        assert "pnl_inr" not in query, "opening fills must be fetched too"
        return _Query(trades)

    async def no_demo():
        return []

    monkeypatch.setattr(trading.Trade, "find", staticmethod(fake_trade_find))
    monkeypatch.setattr(trading.Position, "find", staticmethod(lambda _q: _Query([])))
    monkeypatch.setattr(trading, "sees_every_book", lambda _a: True)
    monkeypatch.setattr(trading, "_demo_user_ids", no_demo)
    trading._ADMIN_PNL_CACHE.clear()
    yield
    trading._ADMIN_PNL_CACHE.clear()


async def test_week_card_takes_off_opening_and_closing_brokerage(fake_db, monkeypatch):
    from app.models import transaction

    monkeypatch.setattr(
        transaction.WalletTransaction, "find", staticmethod(lambda _q: _Query([]))
    )
    admin = Ns(id="broker-1")
    d = (await trading.positions_pnl_summary(admin, None, None)).data
    # −1000 raw − 50 − 60 − 25 = −1135 (was −1060: opening legs left out)
    assert d["week_realised"] == -1135
    assert d["today_realised"] == -1135
