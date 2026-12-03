"""Stop-loss may not be PLACED inside the Sell–Buy spread — added at the
client's request on 3 Dec 2026 (`order_validator.bracket_direction_error`).

With Sell (Bid) 25 / Buy (Ask) 35:
    BUY  / long : SL must be BELOW the Bid  (28 refused, 24 allowed)
    SELL / short: SL must be ABOVE the Ask  (32 refused, 36 allowed)

Only placement changes. When a stop fires is still the 2 Dec rule in
`risk_enforcer._sl_trigger_price` (see test_sl_trigger_rule.py). Targets are
unchanged, and a side the feed doesn't publish falls back to the LTP rule.
"""

from decimal import Decimal

import pytest
from bson import Decimal128

from app.services.order_validator import bracket_direction_error

BID, LTP, ASK = 25, 30, 35


@pytest.mark.parametrize(
    "side, sl, refused",
    [
        ("BUY", 28, True),  # inside the spread
        ("BUY", 34, True),  # inside, near the Buy price
        ("BUY", 25, True),  # on the Sell price itself
        ("BUY", 24.95, False),  # just below the Sell price
        ("BUY", 20, False),
        ("SELL", 32, True),  # inside the spread
        ("SELL", 26, True),  # inside, near the Sell price
        ("SELL", 35, True),  # on the Buy price itself
        ("SELL", 35.05, False),  # just above the Buy price
        ("SELL", 40, False),
    ],
)
def test_client_example(side, sl, refused):
    msg = bracket_direction_error(side, LTP, sl=sl, bid=BID, ask=ASK)
    assert (msg is not None) is refused, msg


def test_message_names_the_spread():
    msg = bracket_direction_error("BUY", LTP, sl=28, bid=BID, ask=ASK)
    assert "Sell price" in msg and "inside the spread" in msg
    assert "25.00" in msg and "35.00" in msg
    msg = bracket_direction_error("SELL", LTP, sl=32, bid=BID, ask=ASK)
    assert "Buy price" in msg and "inside the spread" in msg


def test_long_and_short_aliases():
    assert bracket_direction_error("LONG", LTP, sl=28, bid=BID, ask=ASK)
    assert bracket_direction_error("SHORT", LTP, sl=32, bid=BID, ask=ASK)


def test_no_bid_ask_falls_back_to_ltp():
    # No sides from the feed → the old LTP rule: SL 28 < LTP 30 is fine.
    assert bracket_direction_error("BUY", LTP, sl=28) is None
    assert bracket_direction_error("BUY", LTP, sl=31) is not None
    assert bracket_direction_error("SELL", LTP, sl=32) is None
    assert bracket_direction_error("SELL", LTP, sl=29) is not None


def test_only_the_side_that_matters_is_needed():
    # A long only needs the bid, a short only the ask.
    assert bracket_direction_error("BUY", LTP, sl=28, bid=BID, ask=None)
    assert bracket_direction_error("BUY", LTP, sl=28, bid=None, ask=ASK) is None
    assert bracket_direction_error("SELL", LTP, sl=32, bid=None, ask=ASK)
    assert bracket_direction_error("SELL", LTP, sl=32, bid=BID, ask=None) is None


def test_zero_sides_are_ignored():
    assert bracket_direction_error("BUY", LTP, sl=28, bid=0, ask=0) is None
    assert bracket_direction_error("BUY", LTP, sl=28, bid="0", ask="") is None


def test_money_types():
    assert bracket_direction_error(
        "BUY", Decimal("30"), sl=Decimal128("28"), bid=Decimal("25"), ask=Decimal128("35")
    )
    assert (
        bracket_direction_error(
            "BUY", Decimal("30"), sl="24", bid=Decimal128("25"), ask="35"
        )
        is None
    )


def test_spread_check_runs_even_without_ref():
    # LTP missing (ref 0) used to wave every leg through; the spread is
    # still known, so the SL is still checked against it.
    assert bracket_direction_error("BUY", 0, sl=28, bid=BID, ask=ASK)
    assert bracket_direction_error("BUY", 0, sl=24, bid=BID, ask=ASK) is None


def test_targets_unchanged():
    # A BUY target only has to be above the LTP, as before — inside the
    # spread is allowed for targets.
    assert bracket_direction_error("BUY", LTP, tp=32, bid=BID, ask=ASK) is None
    assert bracket_direction_error("BUY", LTP, tp=29, bid=BID, ask=ASK) is not None
    assert bracket_direction_error("SELL", LTP, tp=28, bid=BID, ask=ASK) is None


def test_ltp_rule_still_applies_outside_the_spread():
    # Bid above the LTP (stale last trade): SL 26 is below the bid but not
    # below the LTP 24 → still refused by the old rule.
    assert bracket_direction_error("BUY", 24, sl=26, bid=27, ask=35) is not None


def test_small_prices_keep_their_digits():
    # DOGE-like prices: two decimals would print Sell 0.05 / Buy 0.05.
    msg = bracket_direction_error("SELL", 0.05448, sl=0.054485, bid=0.05448, ask=0.05449)
    assert "0.05448" in msg and "0.05449" in msg
    assert "0.05 " not in msg and "0.05)" not in msg
    # Normal prices keep two decimals.
    msg = bracket_direction_error("BUY", 30, sl=28, bid=25, ask=35)
    assert "25.00" in msg and "35.00" in msg


@pytest.mark.parametrize(
    "side, sl, where",
    [
        ("BUY", 28, "inside the spread"),  # between Sell and Buy
        ("BUY", 35, "inside the spread"),  # on the Buy price
        ("BUY", 40, "above the market"),  # past the Buy price
        ("SELL", 32, "inside the spread"),
        ("SELL", 25, "inside the spread"),  # on the Sell price
        ("SELL", 20, "below the market"),  # past the Sell price
    ],
)
def test_wording_says_where_the_sl_is(side, sl, where):
    msg = bracket_direction_error(side, LTP, sl=sl, bid=BID, ask=ASK)
    assert where in msg, msg


def test_wording_without_the_other_side():
    # Only the side that matters is known → no spread text, plain wording.
    msg = bracket_direction_error("BUY", LTP, sl=40, bid=BID)
    assert "inside the spread" in msg and "Buy" not in msg.split("—")[1]
