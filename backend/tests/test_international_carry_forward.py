"""Forex, metals / energy and US stock / index CFDs: carry-forward, and the
hours they actually trade (operator, 4 Dec: "forex commodities me bhi cf ka
flow banao ... kitne baje instrument band hota hai, cf kitne baje hoga").

They trade Monday to Friday round the clock and pause at the global rollover,
17:00 New York: 03:30 IST in winter, 02:30 IST in US summer. They had no carry
at all, and the old IST clock reopened them at 04:00 (orders) / 21:00 (exits)
on SUNDAY, while the market only reopens Monday 03:30 IST.
"""

import asyncio
import inspect
from datetime import datetime

from app.api.v1.user import positions
from app.services import market_control_service, order_validator, position_service
from app.utils import time_utils
from app.utils.time_utils import IST, fx_rollover_due, fx_session_open


def ist(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=IST)


def test_the_week_in_winter():
    assert fx_session_open(ist(2026, 12, 4, 23, 0))  # Friday night: still Friday in NY
    assert fx_session_open(ist(2026, 12, 5, 3, 29))  # Saturday 03:29 IST
    assert not fx_session_open(ist(2026, 12, 5, 3, 30))  # 17:00 NY Friday: closed
    assert not fx_session_open(ist(2026, 12, 6, 23, 0))  # Sunday night IST
    assert not fx_session_open(ist(2026, 12, 7, 3, 29))
    assert fx_session_open(ist(2026, 12, 7, 3, 30))  # Monday 03:30 IST: open


def test_us_summer_time_moves_it_an_hour():
    assert fx_session_open(ist(2026, 7, 6, 2, 30))  # Monday 02:30 IST in July
    assert not fx_session_open(ist(2026, 7, 4, 2, 30))  # Saturday 02:30 IST


def test_carry_runs_once_after_each_trading_days_rollover():
    assert fx_rollover_due(ist(2026, 12, 8, 3, 30)) is None  # 17:00 NY: not yet
    assert fx_rollover_due(ist(2026, 12, 8, 3, 31)) == "20261207"  # Monday's carry
    assert fx_rollover_due(ist(2026, 12, 5, 3, 31)) == "20261204"  # Friday's (the weekend)
    assert fx_rollover_due(ist(2026, 12, 6, 12, 0)) is None  # Saturday in NY
    assert fx_rollover_due(ist(2026, 12, 7, 3, 31)) is None  # Sunday 17:01 NY: the open
    # Never mid-session: past 17:30 New York it waits for the next rollover,
    # so a deploy or restart at 15:00 IST does not square anything.
    assert fx_rollover_due(ist(2026, 12, 8, 4, 0)) is None
    assert fx_rollover_due(ist(2026, 12, 4, 15, 0)) is None


def test_a_user_cannot_close_forex_on_a_sunday_night(monkeypatch):
    async def no_opinion(*_a, **_kw):
        return None

    monkeypatch.setattr(market_control_service, "market_control_open", no_opinion)

    def open_at(*when):
        monkeypatch.setattr(time_utils, "now_ist", lambda: ist(*when))
        return asyncio.run(positions._is_segment_market_open_now("FOREX", "EURUSD"))

    assert open_at(2026, 12, 6, 23, 0) is False  # the old gate said open from 21:00
    assert open_at(2026, 12, 7, 10, 0) is True
    assert open_at(2026, 12, 5, 12, 0) is False


def test_the_order_gate_uses_the_same_session():
    assert "fx_session_open(ist)" in inspect.getsource(order_validator)


def test_the_carry_sweep_covers_all_four_and_falls_back_to_new_york():
    assert set(position_service._INTL_CARRY_SEGMENTS) == {"FOREX", "COMMODITIES", "STOCKS", "INDICES"}
    src = inspect.getsource(position_service.intraday_to_carry_loop)
    assert "_due = fx_rollover_due(now)" in src
    assert "await convert_intraday_to_carry(_segs)" in src
