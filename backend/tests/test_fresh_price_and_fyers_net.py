"""Market fills only on a fresh price; Fyers corrects a stale one; no fills on
yesterday's price after the open.

24-30 Dec 2026: ten Fyers mismatches, ~64,400 in the clients' favour. Orders
filled on Zerodha quotes 2.4-6.7 s old (the feed leader's 1 s loop was 2-6 s
behind), Fyers' correct price was thrown away for being more than 0.5 % off,
and at 09:15:38 on 30 Dec a RELIANCE BUY LIMIT filled on 29 Dec's day low.
"""

from __future__ import annotations

import asyncio
import inspect
import time
import types
from decimal import Decimal as D

import pytest

from app.core.exceptions import OrderRejectedError
from app.models._base import OrderAction, OrderType
from app.services import market_data_service
from app.services import matching_engine as me
from app.services.zerodha_service import zerodha


class _ReachedFillError(Exception):
    """The order got past the price checks to fill-price selection."""


def _order(action=OrderAction.BUY, *, is_squareoff=False, close_reason=None):
    return types.SimpleNamespace(
        id="o1",
        user_id="u1",
        action=action,
        order_type=OrderType.MARKET,
        close_reason=close_reason,
        is_squareoff=is_squareoff,
        instrument=types.SimpleNamespace(token="14109954", symbol="PRESTIGE27JANFUT"),
    )


def _fyers(bid, ask):
    async def snap():
        return types.SimpleNamespace(fyers=types.SimpleNamespace(bid=bid, ask=ask))

    return asyncio.ensure_future(snap())


@pytest.fixture
def engine(monkeypatch):
    """Our quote is set per test (a list = successive reads); the fill stops
    right after the checks. No newest-tick quote unless a test sets one."""
    state = {"quote": {}, "fill": None, "newest": None, "reads": 0}

    async def get_quote(token):
        state["reads"] += 1
        q = state["quote"]
        if isinstance(q, list):
            return q[min(state["reads"] - 1, len(q) - 1)]
        return q

    async def newest(token):
        return state["newest"]

    monkeypatch.setattr(me, "_newest_quote", newest)
    monkeypatch.setattr(me, "FILL_FRESH_WAIT_SEC", 0.3)

    def stop(v):
        state["fill"] = v
        raise _ReachedFillError

    monkeypatch.setattr(market_data_service, "get_quote", get_quote)
    monkeypatch.setattr(me, "quantize_money", stop)
    return state


def _quote(age_sec, bid="1692.20", ask="1694.70"):
    return {"bid": bid, "ask": ask, "ltp": "1694.80", "exchange_timestamp": time.time() - age_sec}


def _run(order, fyers=None):
    async def go():
        task = fyers() if callable(fyers) else None
        await me.execute_market_order(order, cached_ltp=D("1694.80"), cached_netting={}, fyers_task=task)

    asyncio.run(go())


def test_a_stale_quote_with_nothing_fresher_is_refused_after_waiting(engine):
    engine["quote"] = _quote(6.7)  # PRESTIGE, 30 Dec
    t0 = time.monotonic()
    with pytest.raises(OrderRejectedError) as e:
        _run(_order())
    assert e.value.code == "STALE_PRICE"
    assert time.monotonic() - t0 >= 0.3  # it waited before refusing
    assert engine["reads"] > 1  # and kept re-reading the quote


def test_the_newest_tick_replaces_a_stale_quote(engine):
    # Leader worker: the 1 s quote is 6.7 s old, the newest tick is fresh.
    engine["quote"] = _quote(6.7)
    engine["newest"] = _quote(0.3, bid="1699.40", ask="1703.40")
    with pytest.raises(_ReachedFillError):
        _run(_order())
    assert engine["fill"] == D("1703.40")


def test_a_fresh_quote_arriving_while_waiting_fills(engine):
    # Other worker: stale, stale, then the shared quote catches up.
    engine["quote"] = [_quote(3.3), _quote(3.4), _quote(0.4, bid="240.70", ask="241.05")]
    with pytest.raises(_ReachedFillError):
        _run(_order())
    assert engine["fill"] == D("241.05")  # MANAPPURAM 30 Dec: the real ask


def test_a_refreshed_quote_still_goes_through_the_fyers_rule(engine):
    # Our stale ask 1,720 is 0.97 % ABOVE Fyers' 1,703.50: Fyers is better for
    # the client, so it is not taken, and the order waits for a fresh quote.
    # The fresh ask 1,703.00 is then within 0.5 % of Fyers -> the higher one.
    engine["quote"] = [
        _quote(4.0, bid="1718.00", ask="1720.00"),
        _quote(0.4, bid="1701.00", ask="1703.00"),
    ]
    with pytest.raises(_ReachedFillError):
        _run(_order(), fyers=lambda: _fyers(D("1699.40"), D("1703.50")))
    assert engine["reads"] >= 2  # it waited for the refresh
    assert engine["fill"] == D("1703.50")


def test_a_fresh_quote_fills(engine):
    engine["quote"] = _quote(0.6)
    with pytest.raises(_ReachedFillError):
        _run(_order())
    assert engine["fill"] == D("1694.70")


def test_a_stale_quote_with_fyers_fills_on_fyers(engine):
    engine["quote"] = _quote(6.7)
    with pytest.raises(_ReachedFillError):
        _run(_order(), fyers=lambda: _fyers(D("1699.40"), D("1703.50")))
    assert engine["fill"] == D("1703.50")  # the real ask, not our 1,694.70


def test_an_exit_is_never_refused(engine):
    engine["quote"] = _quote(6.7)
    with pytest.raises(_ReachedFillError):
        _run(_order(OrderAction.SELL, is_squareoff=True))


def test_an_sl_or_tp_close_is_never_refused(engine):
    engine["quote"] = _quote(6.7)
    with pytest.raises(_ReachedFillError):
        _run(_order(close_reason="SL_HIT"))


def test_a_feed_without_an_exchange_clock_is_not_judged(engine):
    engine["quote"] = {"bid": "1692.20", "ask": "1694.70", "ltp": "1694.80"}  # crypto / forex
    with pytest.raises(_ReachedFillError):
        _run(_order())


def test_fyers_far_worse_refuses_an_open(engine):
    engine["quote"] = _quote(0.5)
    with pytest.raises(OrderRejectedError) as e:
        _run(_order(), fyers=lambda: _fyers(D("1740"), D("1745")))  # 2.97 % above our ask
    assert e.value.code == "PRICE_MOVED"


def test_fyers_far_worse_still_lets_an_exit_through_on_our_price(engine):
    engine["quote"] = _quote(0.5)
    with pytest.raises(_ReachedFillError):
        _run(_order(is_squareoff=True), fyers=lambda: _fyers(D("1740"), D("1745")))
    assert engine["fill"] == D("1694.70")


# ── The newest-tick quote itself ──────────────────────────────────────
def test_newest_quote_rebuilds_a_fresh_tick_through_the_overlay(monkeypatch):
    monkeypatch.setattr(zerodha, "ticks_by_token", {14109954: _quote(0.2)})
    monkeypatch.setattr(market_data_service, "get_quote_instant", lambda tok: {})
    seen = {}

    async def overlay(tok, base, *, allow_rest=True):
        seen["allow_rest"] = allow_rest
        # The admin spread is applied here, not taken raw from Kite.
        return {**_quote(0.2), "bid": "1692.00", "ask": "1695.00"}

    monkeypatch.setattr(market_data_service, "_overlay_all", overlay)
    q = asyncio.run(me._newest_quote("14109954"))
    assert q["ask"] == "1695.00"
    assert seen["allow_rest"] is False  # never a Kite REST call inside an order


def test_newest_quote_is_none_off_the_leader_or_when_the_tick_is_old(monkeypatch):
    monkeypatch.setattr(zerodha, "ticks_by_token", {})
    assert asyncio.run(me._newest_quote("14109954")) is None
    monkeypatch.setattr(zerodha, "ticks_by_token", {14109954: _quote(5.0)})
    assert asyncio.run(me._newest_quote("14109954")) is None
    assert asyncio.run(me._newest_quote("CRYPTO_BTCUSD")) is None


# ── Market open: no fills on the previous session's price ─────────────
def _stamp(days_ago):
    return {"exchange_timestamp": time.time() - days_ago * 86400}


def test_yesterdays_stamp_is_not_today():
    assert me._stamped_today(_stamp(1)) is False
    assert me._stamped_today(_stamp(0)) is True
    assert me._stamped_today({}) is True  # no clock: not judged
    assert me._stamped_today(None) is True


def test_a_zerodha_token_on_yesterdays_tick_waits(monkeypatch):
    monkeypatch.setattr(zerodha, "ticks_by_token", {14110978: _stamp(1)})
    monkeypatch.setattr(market_data_service, "get_quote_instant", lambda tok: _stamp(1))
    assert me._price_is_from_today("14110978") is False  # RELIANCE, 30 Dec 09:15:38


def test_once_today_has_ticked_it_fires(monkeypatch):
    monkeypatch.setattr(zerodha, "ticks_by_token", {14110978: _stamp(0)})
    monkeypatch.setattr(market_data_service, "get_quote_instant", lambda tok: _stamp(0))
    assert me._price_is_from_today("14110978") is True


def test_the_1s_quote_still_on_yesterday_also_waits(monkeypatch):
    monkeypatch.setattr(zerodha, "ticks_by_token", {14110978: _stamp(0)})
    monkeypatch.setattr(market_data_service, "get_quote_instant", lambda tok: _stamp(1))
    assert me._price_is_from_today("14110978") is False


def test_non_zerodha_tokens_are_not_gated():
    assert me._price_is_from_today("CRYPTO_BTCUSD") is True


def test_the_poller_checks_it():
    src = inspect.getsource(me.trigger_pending_orders)
    assert "_price_is_from_today(o.instrument.token)" in src
