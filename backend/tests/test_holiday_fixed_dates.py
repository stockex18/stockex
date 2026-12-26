"""NSE's fixed-date holidays count even when nobody put them on the calendar.

On 25 Dec 2026 the holiday calendar was empty, so Christmas ran as a full
session: "Square off all" filled NSE futures at 24 Dec's frozen price
(operator: "holiday square off not working"). 26 Jan, 1 May, 15 Aug, 2 Oct and
25 Dec are NSE holidays every year, so they are built in; a special session the
admin sets on one of them still opens it. MCX is left to the calendar.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime

from app.services import holiday_service


def _run(coro):
    return asyncio.run(coro)


def _empty_calendar(monkeypatch, *, session=None):
    """No calendar rows at all — except, optionally, one special session."""
    from app.models.holiday import TradingHoliday

    async def find_one(query):
        if query.get("is_full_day") is False and session is not None:
            return session
        return None

    monkeypatch.setattr(TradingHoliday, "find_one", staticmethod(find_one))
    holiday_service.clear_cache()


class _Session:
    is_full_day = False
    open_time = "18:00"
    close_time = "19:00"


def test_christmas_is_an_nse_holiday_with_an_empty_calendar(monkeypatch):
    _empty_calendar(monkeypatch)
    assert _run(holiday_service.is_market_holiday("NSE", date(2026, 12, 25))) is True


def test_every_fixed_date_counts(monkeypatch):
    _empty_calendar(monkeypatch)
    for m, d in ((1, 26), (5, 1), (8, 15), (10, 2), (12, 25)):
        assert _run(holiday_service.is_market_holiday("NSE", date(2027, m, d))) is True, (m, d)


def test_an_ordinary_day_is_still_a_session(monkeypatch):
    _empty_calendar(monkeypatch)
    assert _run(holiday_service.is_market_holiday("NSE", date(2026, 12, 24))) is False


def test_mcx_is_left_to_the_calendar(monkeypatch):
    _empty_calendar(monkeypatch)
    assert _run(holiday_service.is_market_holiday("MCX", date(2026, 12, 25))) is False


def test_a_special_session_opens_a_fixed_date(monkeypatch):
    _empty_calendar(monkeypatch, session=_Session())
    assert _run(holiday_service.is_market_holiday("NSE", date(2027, 1, 26))) is False


def test_a_segment_on_nse_gets_the_built_in_holiday(monkeypatch):
    _empty_calendar(monkeypatch)
    assert _run(holiday_service.is_segment_holiday("NSE_FUTURE", date(2026, 12, 25))) is True
    assert _run(holiday_service.is_segment_holiday("CRYPTO_SPOT", date(2026, 12, 25))) is False


def test_the_year_list_skips_weekends():
    days = dict(holiday_service.fixed_holidays_for_year(2027))
    # 2027: 26 Jan Tue, 1 May Sat, 15 Aug Sun, 2 Oct Sat, 25 Dec Sat.
    assert list(days) == [date(2027, 1, 26)]
    assert days[date(2027, 1, 26)] == "Republic Day"


class _Q:
    def __init__(self, rows):
        self._rows = rows

    def sort(self, *_a):
        return self

    async def to_list(self):
        return self._rows


def test_coverage_warns_when_an_exchange_has_nothing_ahead(monkeypatch):
    from app.models.holiday import TradingHoliday

    class _Row:
        holiday_date = datetime(2027, 3, 4)

    def find(query):
        return _Q([_Row()] if query["exchange"]["$in"] != ["MCX"] else [])

    monkeypatch.setattr(TradingHoliday, "find", staticmethod(find))
    cov = _run(holiday_service.calendar_coverage(today=date(2026, 12, 26)))
    assert cov["warn"] is True
    assert cov["exchanges"]["NSE"] == {"upcoming": 1, "next": "2027-03-04"}
    assert cov["exchanges"]["MCX"] == {"upcoming": 0, "next": None}


def test_coverage_is_quiet_when_both_are_filled_in(monkeypatch):
    from app.models.holiday import TradingHoliday

    class _Row:
        holiday_date = datetime(2027, 3, 4)

    monkeypatch.setattr(TradingHoliday, "find", staticmethod(lambda _q: _Q([_Row()])))
    assert _run(holiday_service.calendar_coverage(today=date(2026, 12, 26)))["warn"] is False


def test_a_built_in_holiday_cannot_be_deleted():
    import inspect

    from app.api.v1.admin import settings as admin_settings

    src = inspect.getsource(admin_settings.delete_holiday)
    assert 'holiday_id.startswith("builtin:")' in src
