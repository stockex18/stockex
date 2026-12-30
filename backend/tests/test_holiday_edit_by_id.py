"""Editing a holiday changes THAT holiday, even when its date moves.

28 Dec 2026: the super admin saved Republic Day on 27 Jan 2027 by mistake and
edited the date to 26 Jan. The save found its row by date + exchange only, so
it added a 26 Jan row and left 27 Jan on the calendar: NSE would have been
shut on an ordinary Wednesday. The edit now sends the row's id.
"""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from app.api.v1.admin import settings as mod
from app.models._base import Exchange


class _FakeHoliday:
    """Stands in for TradingHoliday: an in-memory calendar."""

    rows: list[_FakeHoliday] = []

    def __init__(self, holiday_date, exchange, **fields):
        self.id = PydanticObjectId()
        self.holiday_date = holiday_date
        self.exchange = exchange
        for k, v in fields.items():
            setattr(self, k, v)

    async def insert(self):
        _FakeHoliday.rows.append(self)

    async def save(self):
        pass

    @classmethod
    async def find_one(cls, query):
        lo = query["holiday_date"]["$gte"].date()
        for r in cls.rows:
            if str(r.exchange) == query["exchange"] and r.holiday_date == lo:
                return r
        return None

    @classmethod
    async def get(cls, oid):
        return next((r for r in cls.rows if r.id == oid), None)


@pytest.fixture
def calendar(monkeypatch):
    _FakeHoliday.rows = []
    monkeypatch.setattr(mod, "TradingHoliday", _FakeHoliday)
    monkeypatch.setattr(mod, "_require_super_admin", lambda admin: None)

    async def _log(**kw):
        return None

    monkeypatch.setattr(mod, "log_event", _log)
    monkeypatch.setattr(mod.holiday_service, "clear_cache", lambda: None)
    return _FakeHoliday.rows


ADMIN = SimpleNamespace(id=PydanticObjectId())


def _save(**payload):
    payload.setdefault("exchange", "NSE")
    payload.setdefault("description", "Republic Day")
    return asyncio.run(mod.create_holiday(payload, ADMIN))


def test_editing_the_date_moves_the_holiday(calendar):
    first = _save(holiday_date="2027-01-27")
    _save(holiday_date="2027-01-26", id=first.data["id"])
    assert [r.holiday_date for r in calendar] == [date(2027, 1, 26)]


def test_editing_the_exchange_moves_the_holiday(calendar):
    first = _save(holiday_date="2027-03-10")
    _save(holiday_date="2027-03-10", exchange="MCX", id=first.data["id"])
    assert [(r.holiday_date, r.exchange) for r in calendar] == [(date(2027, 3, 10), Exchange.MCX)]


def test_editing_the_description_keeps_one_row(calendar):
    first = _save(holiday_date="2027-12-25", description="Merry Christmash")
    _save(holiday_date="2027-12-25", description="Merry Christmas", id=first.data["id"])
    assert len(calendar) == 1 and calendar[0].description == "Merry Christmas"


def test_moving_onto_a_day_already_taken_is_refused(calendar):
    first = _save(holiday_date="2027-01-27")
    _save(holiday_date="2027-01-26")
    with pytest.raises(HTTPException) as e:
        _save(holiday_date="2027-01-26", id=first.data["id"])
    assert e.value.status_code == 409
    assert sorted(r.holiday_date for r in calendar) == [date(2027, 1, 26), date(2027, 1, 27)]


def test_editing_a_deleted_holiday_says_so(calendar):
    with pytest.raises(HTTPException) as e:
        _save(holiday_date="2027-01-26", id=str(PydanticObjectId()))
    assert e.value.status_code == 404
    assert calendar == []


def test_adding_an_existing_day_still_edits_it(calendar):
    _save(holiday_date="2027-11-08", description="Diwali")
    _save(holiday_date="2027-11-08", description="Diwali Laxmi Pujan")
    assert len(calendar) == 1 and calendar[0].description == "Diwali Laxmi Pujan"


def test_a_built_in_id_adds_a_row(calendar):
    _save(holiday_date="2027-01-26", id="builtin:2027-01-26")
    assert [r.holiday_date for r in calendar] == [date(2027, 1, 26)]
