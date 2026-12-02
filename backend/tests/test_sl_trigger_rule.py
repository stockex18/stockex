"""Stop-loss trigger rule — changed specifically at the client's request; the
client approved this logic with an example on 2 Dec 2026 (the example is
quoted in `risk_enforcer._sl_trigger_price`'s docstring).

    SELL position: the stop fires when Bid >= SL or LTP >= SL
    BUY  position: the stop fires when Ask <= SL or LTP <= SL

(It used to fire on the close side — Ask for a short, Bid for a long — so the
spread alone could trigger it.) The scenarios below are the ones the client
was shown; S2 / B2 are the cases that change. Targets are not touched.
"""

from decimal import Decimal

import pytest

from app.services.risk_enforcer import _sl_trigger_price

D = Decimal


def q(bid, ltp, ask):
    return {"bid": bid, "ask": ask}, ltp


# ── SELL position, Stop Loss 1,25,500 ─────────────────────────────────
@pytest.mark.parametrize(
    "name, bid, ltp, ask, fires",
    [
        ("S1 everything below", 125300, 125320, 125340, False),
        ("S2 only Ask crossed (old rule fired)", 125470, 125480, 125510, False),
        ("S3 LTP reached", 125480, 125500, 125520, True),
        ("S4 Bid crossed, LTP lagging", 125505, 125490, 125525, True),
    ],
)
def test_sell_position(name, bid, ltp, ask, fires):
    quote, last = q(bid, ltp, ask)
    assert (_sl_trigger_price(False, D("125500"), last, quote) is not None) is fires, name


# ── BUY position, Stop Loss 1,24,500 ──────────────────────────────────
@pytest.mark.parametrize(
    "name, bid, ltp, ask, fires",
    [
        ("B1 everything above", 124660, 124680, 124700, False),
        ("B2 only Bid crossed (old rule fired)", 124490, 124520, 124530, False),
        ("B3 LTP reached", 124480, 124500, 124520, True),
        ("B4 Ask crossed, LTP lagging", 124470, 124510, 124495, True),
    ],
)
def test_buy_position(name, bid, ltp, ask, fires):
    quote, last = q(bid, ltp, ask)
    assert (_sl_trigger_price(True, D("124500"), last, quote) is not None) is fires, name


def test_rohan_1_dec_1206_would_not_fire():
    """GOLD27FEBFUT short, SL 1,25,801: Bid 1,25,787 / LTP 1,25,791 /
    Ask 1,25,822. The old rule fired on the Ask; the new one waits."""
    assert _sl_trigger_price(False, D("125801"), D("125791"), {"bid": 125787, "ask": 125822}) is None


def test_the_price_that_crossed_is_returned():
    assert _sl_trigger_price(False, D("125500"), D("125490"), {"bid": 125505, "ask": 125525}) == D("125505")
    assert _sl_trigger_price(True, D("124500"), D("124500"), {"bid": 124480, "ask": 124520}) == D("124500")


@pytest.mark.parametrize("quote", [{}, None, {"bid": None, "ask": 0}, {"bid": "", "ask": "0"}])
def test_no_depth_falls_back_to_ltp_alone(quote):
    """Illiquid / equity snapshots publish no bid-ask: the LTP still counts."""
    assert _sl_trigger_price(False, D("100"), D("100.5"), quote) == D("100.5")
    assert _sl_trigger_price(False, D("100"), D("99.5"), quote) is None
    assert _sl_trigger_price(True, D("100"), D("99"), quote) == D("99")


def test_a_zero_or_missing_price_never_fires():
    """A dead tick (0) must not read as 'price fell through the stop'."""
    assert _sl_trigger_price(True, D("100"), 0, {"bid": 0, "ask": 0}) is None
    assert _sl_trigger_price(True, D("100"), None, None) is None
