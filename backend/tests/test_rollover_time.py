"""Intraday→carry rollover fire time.

The loop compares `(now.hour, now.minute) >= fire_after` as a TUPLE, so a
minute value that overflows past 59 never matches and the sweep is silently
skipped for the whole day — no carry, no force-close of under-margined
positions. These guard that arithmetic.
"""

from __future__ import annotations

from datetime import time

from app.services.position_service import ROLLOVER_DELAY_MIN, rollover_fire_after
from app.utils.time_utils import MCX_CLOSE as PLATFORM_MCX_CLOSE
from app.utils.time_utils import NSE_BSE_CLOSE

NSE_CLOSE = time(15, 30)
MCX_CLOSE = time(23, 30)


def test_nse_carry_fires_at_1547():
    """Client, 28 Dec 2026: carry forward at 15:47, two minutes after the
    platform's 15:45 close — not 15:57. From 15:45 a user can no longer exit
    by hand, so a 12-minute wait only delayed the part-close of positions
    nobody could act on."""
    assert time(15, 45) == NSE_BSE_CLOSE
    assert rollover_fire_after(NSE_BSE_CLOSE, "INDIAN_EQUITY_FNO") == (15, 47)


def test_mcx_carry_fires_one_minute_after_its_close():
    assert rollover_fire_after(PLATFORM_MCX_CLOSE, "MCX") == (23, 56)


def test_mcx_still_fires_one_minute_after_close():
    """The NSE change must not drag MCX along with it."""
    assert rollover_fire_after(MCX_CLOSE, "MCX") == (23, 31)


def test_unknown_group_defaults_to_one_minute():
    assert rollover_fire_after(time(9, 0), "CRYPTO_SOMETHING") == (9, 1)


def test_delay_carries_into_the_hour():
    """15:59 + 2 = 16:01, never the unmatchable 15:61."""
    assert rollover_fire_after(time(15, 59), "INDIAN_EQUITY_FNO") == (16, 1)


def test_never_spills_past_midnight():
    """A late close + delay must still fire the same day, not never."""
    h, m = rollover_fire_after(time(23, 59), "INDIAN_EQUITY_FNO")
    assert (h, m) == (23, 59)
    assert 0 <= m <= 59


def test_every_configured_delay_produces_a_reachable_minute():
    for close_t in (NSE_CLOSE, MCX_CLOSE):
        for group in ROLLOVER_DELAY_MIN:
            h, m = rollover_fire_after(close_t, group)
            assert 0 <= h <= 23, (group, close_t)
            assert 0 <= m <= 59, (group, close_t)
