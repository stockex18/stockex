"""Is this exchange actually open today? The calendar the admin maintains.

The `trading_holidays` collection had an admin screen and CRUD endpoints from
day one, but nothing in the trading path ever read it: `is_weekend` was the
only "is the market shut" signal anywhere. So on a holiday the platform ran a
full day — the risk enforcer stopped positions out against the previous
session's frozen tick, the 15:41 sweep squared off intraday positions, and any
contract expiring that day settled at a price the exchange never printed.

One helper, read from the three places that decide whether a session exists.
Half-days and Muhurat sessions are NOT holidays — the market does open — so
only `is_full_day` rows count here.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

logger = logging.getLogger(__name__)

# The collection keeps one calendar per exchange. A position's segment name is
# what we have at the call sites, so map it here rather than at each of them.
_NSE_PREFIXES = ("NSE", "BSE", "NFO", "BFO")

# (exchange, iso date) -> (answered_at, is a full-day holiday). Short TTL
# because each gunicorn worker caches separately: the admin's edit lands in one
# worker, so the others must age their answer out rather than wait for a
# message that never crosses the process boundary.
_CACHE_TTL_SEC = 60.0
_cache: dict[tuple[str, str], tuple[float, bool]] = {}

# NSE's fixed-date holidays: closed every year on the same calendar date, so
# they count even when nobody added them to the calendar. On 25 Dec 2026 the
# calendar was empty and Christmas ran as a full session — "Square off all"
# filled NSE futures at 24 Dec's frozen price. Moving holidays (Holi, Diwali,
# Eid …) still have to be entered. MCX is left to the calendar: it often keeps
# its evening session on these days.
FIXED_NSE_HOLIDAYS: dict[tuple[int, int], str] = {
    (1, 26): "Republic Day",
    (5, 1): "Maharashtra Day",
    (8, 15): "Independence Day",
    (10, 2): "Gandhi Jayanti",
    (12, 25): "Christmas",
}

#: How far ahead the calendar should reach. NSE has ~15 full-day holidays a
#: year, so a window this long with none in it means it was never filled in.
COVERAGE_WINDOW_DAYS = 120


def fixed_holiday_name(exchange: str | None, d: date) -> str | None:
    """The built-in holiday on `d` for `exchange`, or None."""
    if exchange != "NSE":
        return None
    return FIXED_NSE_HOLIDAYS.get((d.month, d.day))


def clear_cache() -> None:
    """Called by the admin holiday endpoints so the edit lands at once in the
    worker that served the request; the rest follow within the TTL."""
    _cache.clear()
    _session_cache.clear()


def exchange_for_segment(segment: str | None) -> str | None:
    """NSE / MCX for the Indian exchanges, None for the 24x7 and 24x5 feeds
    (crypto, forex) — those never have a holiday to observe."""
    if not segment:
        return None
    seg = str(segment).upper()
    if seg.startswith("MCX"):
        return "MCX"
    if seg.startswith(_NSE_PREFIXES):
        return "NSE"
    return None


async def is_market_holiday(exchange: str | None, d: date | None = None) -> bool:
    """True when `exchange` has a FULL-day holiday on `d` (default: today IST):
    a full-day row on the calendar, or one of NSE's fixed-date holidays
    (`FIXED_NSE_HOLIDAYS`) unless the calendar sets a special session that day.

    Returns False for an unknown exchange, and False on any calendar lookup
    error — a database hiccup must not silently freeze trading for everyone.
    A fixed-date holiday stays a holiday on a lookup error: those dates are
    never trading days.
    """
    if not exchange:
        return False
    if d is None:
        from app.utils.time_utils import now_ist

        d = now_ist().date()

    import time as _t

    key = (exchange, d.isoformat())
    hit = _cache.get(key)
    if hit is not None and (_t.monotonic() - hit[0]) < _CACHE_TTL_SEC:
        return hit[1]

    if fixed_holiday_name(exchange, d):
        # Only a special session the admin set for that day opens it.
        out = await special_session(exchange, d) is None
        _cache[key] = (_t.monotonic(), out)
        return out

    try:
        from app.models.holiday import TradingHoliday

        # Stored as a BSON datetime at midnight; match the whole day rather
        # than relying on how a `date` is encoded at query time.
        lo = datetime.combine(d, time.min)
        # NSE / BSE / NFO / BFO share one calendar in practice, and the admin
        # screen lets either name be picked — so a row filed under BSE must
        # still close an NSE position. MCX keeps its own.
        names = ["MCX"] if exchange == "MCX" else ["NSE", "BSE", "NFO", "BFO"]
        row = await TradingHoliday.find_one(
            {
                "exchange": {"$in": names},
                "holiday_date": {"$gte": lo, "$lt": lo + timedelta(days=1)},
                "is_full_day": True,
            }
        )
        out = row is not None
    except Exception:
        logger.warning("holiday_lookup_failed", exc_info=True)
        return False

    _cache[key] = (_t.monotonic(), out)
    return out


async def is_segment_holiday(segment: str | None, d: date | None = None) -> bool:
    """Segment-flavoured wrapper for call sites that hold a position/instrument."""
    return await is_market_holiday(exchange_for_segment(segment), d)


async def calendar_coverage(today: date | None = None, days: int = COVERAGE_WINDOW_DAYS) -> dict:
    """Does the calendar reach ahead? Per exchange: full-day holidays entered
    for the next `days` days (built-ins not counted — they are the safety net,
    not the calendar) and the next one. `warn` when any exchange has none, so
    the super admin is told before a holiday runs as a trading day."""
    from app.models.holiday import TradingHoliday
    from app.utils.time_utils import now_ist

    today = today or now_ist().date()
    lo = datetime.combine(today, time.min)
    hi = lo + timedelta(days=days)
    out: dict = {"window_days": days, "exchanges": {}, "warn": False}
    for ex, names in (("NSE", ["NSE", "BSE", "NFO", "BFO"]), ("MCX", ["MCX"])):
        rows = await TradingHoliday.find(
            {
                "exchange": {"$in": names},
                "holiday_date": {"$gte": lo, "$lt": hi},
                "is_full_day": True,
            }
        ).sort("holiday_date").to_list()
        nxt = rows[0].holiday_date if rows else None
        out["exchanges"][ex] = {
            "upcoming": len(rows),
            "next": nxt.date().isoformat() if isinstance(nxt, datetime) else (nxt.isoformat() if nxt else None),
        }
        if not rows:
            out["warn"] = True
    return out


def fixed_holidays_for_year(year: int) -> list[tuple[date, str]]:
    """The built-in NSE holidays of `year`, weekends left out (no session then)."""
    out = []
    for (m, dd), name in sorted(FIXED_NSE_HOLIDAYS.items()):
        d = date(year, m, dd)
        if d.weekday() < 5:
            out.append((d, name))
    return out


# ── Special sessions (Diwali Muhurat and the like) ──────────────────────────
# A day row that is NOT a full-day holiday but carries an open and a close time
# is that exchange's ONLY session that day, weekend or not: Muhurat trading on
# a Sunday, or a short session on a weekday. Every gate that decides "is this
# market open" (order entry, user exit, pending orders, SL/TP/stop-out, the
# carry sweep, the quote freeze) asks here FIRST and, when there is one, uses
# it instead of its own weekday clock. Seven places used to keep their own
# answer, so a session added to one was still shut in the other six.
_session_cache: dict[tuple[str, str], tuple[float, tuple[time, time] | None]] = {}


async def special_session(exchange: str | None, d: date | None = None) -> tuple[time, time] | None:
    """(open, close) IST of `exchange`'s special session on `d` (default
    today IST), or None for a normal day. Fails to None: a lookup error must
    never open a market."""
    if not exchange:
        return None
    if d is None:
        from app.utils.time_utils import now_ist

        d = now_ist().date()

    import time as _t

    key = (exchange, d.isoformat())
    hit = _session_cache.get(key)
    if hit is not None and (_t.monotonic() - hit[0]) < _CACHE_TTL_SEC:
        return hit[1]

    out: tuple[time, time] | None = None
    try:
        from app.models.holiday import TradingHoliday
        from app.utils.time_utils import parse_hhmm

        lo = datetime.combine(d, time.min)
        names = ["MCX"] if exchange == "MCX" else ["NSE", "BSE", "NFO", "BFO"]
        row = await TradingHoliday.find_one(
            {
                "exchange": {"$in": names},
                "holiday_date": {"$gte": lo, "$lt": lo + timedelta(days=1)},
                "is_full_day": False,
                "open_time": {"$nin": [None, ""]},
                "close_time": {"$nin": [None, ""]},
            }
        )
        if row is not None and not row.is_full_day and row.open_time and row.close_time:
            o, c = parse_hhmm(row.open_time), parse_hhmm(row.close_time)
            if o < c:
                out = (o, c)
    except Exception:
        logger.warning("special_session_lookup_failed", exc_info=True)
        return None

    _session_cache[key] = (_t.monotonic(), out)
    return out


def session_closed(ss: tuple[time, time], now: datetime, grace_sec: int = 0) -> bool:
    """Is `now` (IST) outside the special session `ss`? Open from the start
    minute, shut AT the end minute (14:20-15:30: 15:29 open, 15:30 shut).
    `grace_sec` also counts the first seconds after the open as closed (the
    risk enforcer's wait for the first real tick)."""
    t = now.time()
    if t < ss[0] or t >= ss[1]:
        return True
    if grace_sec:
        opened = datetime.combine(now.date(), ss[0], tzinfo=now.tzinfo)
        return (now - opened).total_seconds() < grace_sec
    return False


async def special_session_closed(
    segment: str | None, now: datetime | None = None, grace_sec: int = 0
) -> bool | None:
    """None: no special session for this segment's exchange today, use the
    normal hours. True / False: today trades only in that session, and `now`
    is outside / inside it."""
    from app.utils.time_utils import now_ist

    now = now or now_ist()
    ss = await special_session(exchange_for_segment(segment), now.date())
    return None if ss is None else session_closed(ss, now, grace_sec)
