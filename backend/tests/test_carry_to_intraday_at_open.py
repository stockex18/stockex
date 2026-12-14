"""A carried position goes back to intraday margin when the market opens.

Client, 14 Dec 2026: "Once the client enters the trade it should be intraday.
At the closing it should act according to carry forward margin. As soon as the
market opens, the trades automatically convert into intraday margin."

CL15944091 carried SILVERM27FEBFUT from 10 Dec. The position stayed NRML for
good, and because the book is netted, the 5 qty bought at 16:02 on 14 Dec were
booked NRML too and paid overnight margin on the day they were bought.
"""

from __future__ import annotations

import inspect
from decimal import Decimal

from app.services import position_service as ps

OPEN = inspect.getsource(ps.convert_carry_to_intraday)
LOOP = inspect.getsource(ps.intraday_to_carry_loop)


# ── the intraday margin itself ──────────────────────────────────────────────

def test_times_mode_uses_the_intraday_leverage():
    s = {"margin_calc_mode": "times", "leverage": 500, "margin_percentage": 100,
         "overnight_leverage": 70}
    m = ps.intraday_margin(s, qty=Decimal("5"), mark=Decimal("150000"), lot_size=5)
    assert m == Decimal("1500.00")  # 5 x 150000 / 500, not / 70


def test_fixed_mode_is_per_lot():
    s = {"margin_calc_mode": "fixed", "fixed_margin_per_lot": 2000,
         "overnight_fixed_margin_per_lot": 9000}
    m = ps.intraday_margin(s, qty=Decimal("10"), mark=Decimal("1"), lot_size=5)
    assert m == Decimal("4000.00")


def test_strike_margin_only_for_a_written_option():
    s = {"margin_calc_mode": "strike_pct", "strike_margin_rate": Decimal("0.03"),
         "margin_percentage": 100, "leverage": 1}
    short = ps.intraday_margin(s, qty=Decimal("75"), mark=Decimal("12"), lot_size=75,
                               strike=Decimal("24000"), is_short_option=True)
    long_ = ps.intraday_margin(s, qty=Decimal("75"), mark=Decimal("12"), lot_size=75,
                               strike=Decimal("24000"), is_short_option=False)
    assert short == Decimal("54000.00")  # 75 x 24000 x 0.03
    assert long_ == Decimal("900.00")    # bought option: premium, as the validator


# ── the open sweep ──────────────────────────────────────────────────────────

def test_only_carried_positions_are_touched():
    assert '"product_type": _PT.NRML.value' in OPEN
    assert "pos.product_type = _PT.MIS" in OPEN


def test_it_resolves_the_intraday_tier():
    assert 'product_type="MIS"' in OPEN
    assert "intraday_margin(" in OPEN


def test_expiry_day_and_pledge_are_left_alone():
    assert "_exp == today" in OPEN
    assert "is_pledge" in OPEN


def test_released_margin_goes_back_to_the_wallet():
    assert "wallet_router.release_margin(pos.user_id, pos.segment_type, -delta)" in OPEN
    assert "recompute_used_margin" in OPEN


def test_an_unfundable_increase_keeps_the_carry_instead():
    # Never leave a position under-margined, and never square from here.
    i = OPEN.index("wallet_router.block_margin(")
    assert "kept_carry" in OPEN[i : i + 300]
    assert "place_order" not in OPEN


def test_a_zero_margin_does_not_free_the_carry():
    assert "if new_margin <= 0:" in OPEN


# ── wired into the session loop ─────────────────────────────────────────────

def test_runs_once_a_day_inside_the_session():
    assert "convert_carry_to_intraday(group_set)" in LOOP
    assert 'f"OPEN:{group_name}"' in LOOP
    assert "_rollover_already_done(_open_key, day_key)" in LOOP
    assert "market_open_time_for_segment" in LOOP
    # before the close, so a late restart cannot undo tonight's carry
    assert "< (_close_t0.hour, _close_t0.minute)" in LOOP


def test_open_runs_before_the_close_sweep_in_the_loop():
    assert LOOP.index("convert_carry_to_intraday(") < LOOP.index(
        "convert_intraday_to_carry(group_set)"
    )


# ── every instrument (client, 14 Dec: "for all instrument regardless of type") ──

SWEEP = inspect.getsource(ps.convert_intraday_to_carry)


def test_crypto_opens_at_its_market_control_open_time():
    assert 'MarketControl.segment_name == "CRYPTO"' in LOOP
    assert '"OPEN:CRYPTO"' in LOOP
    assert "_mco.open_time" in LOOP


def test_international_opens_after_the_rollover_or_at_market_control():
    assert 'f"OPEN:{_row}"' in LOOP
    assert "fx_session_open(now)" in LOOP
    # never inside the rollover window, so the carry is booked first
    assert "_time(17, 0) <= _ny.time() < _time(17, 30)" in LOOP


def test_session_window_handles_a_session_past_midnight():
    from datetime import datetime, time

    at = lambda h, m: datetime(2026, 12, 14, h, m)  # noqa: E731
    assert ps._in_session(at(9, 0), time(9, 0), time(23, 0))
    assert not ps._in_session(at(23, 0), time(9, 0), time(23, 0))
    assert ps._in_session(at(1, 0), time(6, 0), time(4, 0))
    assert not ps._in_session(at(5, 0), time(6, 0), time(4, 0))


def test_a_carried_nrml_position_is_raised_to_carry_margin_at_the_close():
    # Crypto / forex are NRML from the first fill at the intraday tier, so the
    # close used to leave them on intraday margin overnight.
    assert "pos.product_type != _PT.NRML or delta <= 0" in SWEEP
    assert "refreshed.product_type in (_PT.MIS, _PT.NRML)" in SWEEP
    assert "refreshed.product_type not in (_PT.MIS, _PT.NRML)" in SWEEP
