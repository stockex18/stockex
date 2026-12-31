"""Internal B-Book matching engine.

For market orders we fill immediately at the current LTP.
For limit / SL / SL-M orders, the order is parked OPEN — a background
poller (Phase 4 Celery) walks pending orders and fills any whose conditions
are met. This file ships the **immediate-fill** path used by `order_service`.

CRITICAL: orders are NEVER routed to an external exchange.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from beanie import PydanticObjectId
from bson import Decimal128

from app.core.exceptions import InsufficientFundsError, OrderRejectedError
from app.models._base import OrderAction, OrderType
from app.models.order import Order, OrderStatus
from app.models.trade import Trade
from app.services import (
    brokerage_calculator,
    market_data_service,
    netting_service,
    position_service,
    wallet_router,
    wallet_service,
)
from app.utils.decimal_utils import quantize_money, to_decimal
from app.utils.time_utils import IST, now_ist, now_utc

logger = logging.getLogger(__name__)


def _trade_number() -> str:
    return f"T{now_utc().strftime('%y%m%d')}{secrets.token_hex(4).upper()}"


def is_crossed_quote(bid: Decimal | None, ask: Decimal | None) -> bool:
    """True when a quote is mathematically invalid — the bid is ABOVE the ask.

    STRICTLY greater-than on purpose. `bid == ask` is a LOCKED quote: normal in
    a thin book, and exactly what several of our feeds emit when they set
    bid = ask = ltp. `>=` here would discard almost every quote we receive.

    A crossed quote never occurs in a real market; it only comes from a stale
    or mis-merged tick. So this can be treated as invalid data with no risk of
    a false positive on legitimate trading.
    """
    return bid is not None and ask is not None and bid > ask


#: How long a market fill waits for the Fyers quote that was requested when
#: the order was placed (usually back in 25-40 ms, before the engine runs).
FYERS_FILL_WAIT_SEC = 0.25
#: Up to this far from ours, Fyers is simply the fresher market (either way).
FYERS_MAX_GAP = Decimal("0.005")  # 0.5 %
#: Beyond FYERS_MAX_GAP Fyers is still taken when it is WORSE for the client,
#: up to this far: our own quote is the one most likely to be stale. Every
#: Fyers mismatch of 24-30 Dec 2026 was 0.52-0.86 % in the client's favour
#: on a quote 2-6 s old, and the old 0.5 % cut-off threw the right price away.
FYERS_WORSE_CAP = Decimal("0.02")  # 2 %
#: A quote whose exchange stamp is older than this is not filled on: the same
#: 2 s the order validator and the screen use for "stale".
FILL_MAX_QUOTE_AGE_SEC = 2.0


class FyersFarOffError(Exception):
    """Fyers is worse for the client by more than FYERS_WORSE_CAP: either the
    market has moved a long way since our quote or one feed is wrong."""


def _quote_age_sec(quote: dict[str, Any] | None) -> float | None:
    """Seconds since the exchange stamped this quote, or None when the feed
    carries no exchange clock (Infoway crypto / forex)."""
    try:
        ets = float((quote or {}).get("exchange_timestamp") or 0)
    except (TypeError, ValueError):
        return None
    if ets <= 0:
        return None
    return time.time() - ets


def _stamped_today(src: dict[str, Any] | None) -> bool:
    """False only when `src` carries an exchange stamp from an earlier IST day.

    Kite re-sends the previous session's last packet when the socket comes up,
    so for the first seconds after 09:15 a contract can still read yesterday's
    price and range. 30 Dec 2026: RELIANCE27JANFUT read 15:44:59 (29 Dec) data
    until 09:15:44, and a BUY LIMIT 1222.20 filled on yesterday's day low.
    """
    try:
        ets = float((src or {}).get("exchange_timestamp") or 0)
    except (TypeError, ValueError):
        return True
    if ets <= 0:
        return True
    return datetime.fromtimestamp(ets, IST).date() == now_ist().date()


def _price_is_from_today(token: str) -> bool:
    """Both the raw tick and the 1 s quote of a Zerodha token are from today's
    session (or carry no stamp at all). Non-Zerodha tokens always pass."""
    tok = str(token)
    if not tok.isdigit():
        return True
    try:
        from app.services.zerodha_service import zerodha as _zs

        raw = _zs.ticks_by_token.get(int(tok))
    except Exception:  # noqa: BLE001 — no websocket on this worker
        raw = None
    return _stamped_today(raw) and _stamped_today(market_data_service.get_quote_instant(tok))


#: How long a market fill may wait for a fresh quote before it is refused.
FILL_FRESH_WAIT_SEC = 1.0
_FILL_FRESH_POLL_SEC = 0.1


def _is_fresh(quote: dict[str, Any] | None) -> bool:
    """Not provably stale: no exchange clock (crypto / forex) counts as fresh."""
    age = _quote_age_sec(quote)
    return age is None or age <= FILL_MAX_QUOTE_AGE_SEC


async def _newest_quote(token: str) -> dict[str, Any] | None:
    """A quote built from the newest Zerodha tick, or None.

    Only the feed-leader worker holds the raw ticks (`ticks_by_token`, written
    on every tick); its shared 1 s quote can run seconds behind them when the
    tick loop is slow. The quote is rebuilt through the normal overlay, so the
    admin's segment spread still applies — the raw Kite bid/ask would skip it.
    None on any other worker, for a non-Zerodha token, or if the newest tick
    is itself older than FILL_MAX_QUOTE_AGE_SEC.
    """
    tok = str(token)
    if not tok.isdigit():
        return None
    try:
        from app.services.zerodha_service import zerodha as _zs

        raw = _zs.ticks_by_token.get(int(tok))
    except Exception:  # noqa: BLE001 — no websocket on this worker
        return None
    age = _quote_age_sec(raw)
    if not raw or age is None or age > FILL_MAX_QUOTE_AGE_SEC:
        return None
    try:
        q = await market_data_service._overlay_all(  # noqa: SLF001 — same pipeline get_quote uses
            tok, dict(market_data_service.get_quote_instant(tok) or {}), allow_rest=False
        )
    except Exception:  # noqa: BLE001
        return None
    age = _quote_age_sec(q)
    return q if age is not None and age <= FILL_MAX_QUOTE_AGE_SEC else None


async def _wait_for_fresh_quote(token: str, wait_sec: float | None = None) -> dict[str, Any] | None:
    """Poll for a fresh quote for up to `wait_sec` (default FILL_FRESH_WAIT_SEC)
    seconds; None if none came.

    Kite sends roughly one packet a second per contract, so a quote that is
    2-3 s old is usually replaced within a second. Waiting that long costs the
    client a fraction of a second; refusing costs them a retry.
    """
    deadline = time.monotonic() + (FILL_FRESH_WAIT_SEC if wait_sec is None else wait_sec)
    while True:
        q = await _newest_quote(token)
        if q is None:
            try:
                q = await market_data_service.get_quote(token)
            except Exception:  # noqa: BLE001
                q = None
        if q and _quote_age_sec(q) is not None and _is_fresh(q):
            return q
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(_FILL_FRESH_POLL_SEC)


async def _fyers_live_side(task: Any, action: OrderAction, kite_side: Decimal | None) -> Decimal | None:
    """The Fyers ask (BUY) / bid (SELL) taken at placement, or None.

    Our Zerodha quote is up to a second old: Kite ticks about once a second,
    so in a fast market a fill landed on the previous second's price. On
    25-26 Nov CL23171371's GOLD26DECFUT market orders filled at our last tick
    while the market had moved: BUY 1,20,430 with the real ask at 1,20,494, a
    SELL 1,20,585 with the real bid at 1,20,544. Fyers' quote, read the moment
    the order was placed, was right every time (it matched our NEXT tick), so
    the fill uses it (operator, 26 Nov: "Fyers ka price"). Anything wrong with
    it - not connected, slow, crossed, or far from ours - and the fill keeps
    our own quote, as before.

    Broker's favour only (operator, 4 Dec): Fyers is taken only when it is
    worse for the client - a higher BUY, a lower SELL. Otherwise our own
    price stands. So a BUY fills at the higher of the two, a SELL at the
    lower."""
    if task is None:
        return None
    try:
        snap = await asyncio.wait_for(asyncio.shield(task), timeout=FYERS_FILL_WAIT_SEC)
    except Exception:  # noqa: BLE001 — timeout / Fyers error: our own quote stands
        return None
    q = getattr(snap, "fyers", None)
    if q is None:
        return None
    bid = to_decimal(q.bid) if q.bid else None
    ask = to_decimal(q.ask) if q.ask else None
    if bid is not None and ask is not None and bid > ask:
        return None  # crossed: not a quote anyone could trade on
    side = ask if action == OrderAction.BUY else bid
    if side is None or side <= 0:
        return None
    if not kite_side or kite_side <= 0:
        return side
    worse_for_client = side > kite_side if action == OrderAction.BUY else side < kite_side
    gap = abs(side - kite_side) / kite_side
    if gap > FYERS_MAX_GAP:
        # Further off than a fresher tick explains. When it is BETTER for the
        # client, ours stands (Fyers is never taken in the client's favour).
        # When it is WORSE, ours is most likely the stale one: take Fyers up to
        # FYERS_WORSE_CAP (31 Dec 2026, client: Zerodha price fast and
        # accurate, fewer Fyers deviations). Beyond that, the caller decides.
        if not worse_for_client:
            return None
        if gap > FYERS_WORSE_CAP:
            logger.warning(
                "matching_engine_fyers_far_off",
                extra={"fyers": str(side), "ours": str(kite_side), "action": str(action)},
            )
            raise FyersFarOffError(f"Fyers {side} vs ours {kite_side}")
        logger.info(
            "matching_engine_fyers_beyond_gap_taken",
            extra={"fyers": str(side), "ours": str(kite_side), "action": str(action)},
        )
        return side
    return max(side, kite_side) if action == OrderAction.BUY else min(side, kite_side)


#: How far the clicked button price may sit from our quote and still count.
BUTTON_MAX_GAP = Decimal("0.01")  # 1 %


def _button_price(
    action: OrderAction,
    expected: Decimal | None,
    bid: Decimal | None,
    ask: Decimal | None,
    ours: Decimal | None,
) -> Decimal | None:
    """The price on the button the client clicked: the base of a MARKET fill
    (operator, 7 Dec: "jo price button me chalta user click kare to wahi fill
    ho"). Our quote can be a tick newer than the screen, so a BUY used to fill
    below the button pressed. Fyers then moves it only in the broker's favour.

    None (our quote is used) when it is missing, more than 1 % from ours, or
    our book is gone (crossed / no bid-ask). Never better for the client than
    the market: a BUY never fills below our ask, a SELL never above our bid.
    It used to allow anything up to the FAR side, so a stale screen bought at
    our bid (UNITDSPR, 24 Dec 2026: BUY at 1,338.80 with the ask at 1,342.00).
    """
    if not expected or expected <= 0 or not ours or ours <= 0:
        return None
    if abs(expected - ours) / ours > BUTTON_MAX_GAP:
        return None
    if action == OrderAction.BUY:
        return max(expected, ask) if ask and ask > 0 else None
    return min(expected, bid) if bid and bid > 0 else None


async def execute_market_order(
    order: Order,
    *,
    cached_ltp: Decimal | None = None,
    cached_netting: dict[str, Any] | None = None,
    expected_price: Decimal | None = None,
    force_fill_price: Decimal | None = None,
    fyers_task: Any | None = None,
) -> Trade:
    """Immediately fill a MARKET order, generate a Trade, update positions/
    holdings, debit charges + (settle PnL if closing).

    Fill-price selection (in priority order):

      1. ``force_fill_price`` — an admin Manual / system price, honoured exactly.
      2. Live ask (for BUY) / bid (for SELL): Fyers' quote from the moment of
         placement when it is back and sane (``fyers_task``), else ours. A
         MARKET order fills here whatever the panel showed; ``expected_price``
         only counts for the SL / TP closes that keep their trigger.
      3. LTP — last resort fallback, used when bid/ask are missing (mock
         feed, off-hours).

    Performance: accepts ``cached_ltp`` and ``cached_netting`` from the
    validator to eliminate duplicate fetches. All independent DB writes
    are batched with ``asyncio.gather`` to minimise round-trips.
    """
    from app.models.position import Position, PositionStatus
    from app.models.transaction import TransactionType

    ltp = cached_ltp if cached_ltp is not None else await market_data_service.get_ltp(order.instrument.token)

    # Snapshot the raw mid/last price BEFORE fill-price selection (and the
    # per-pool broker spread further down) overwrite `ltp`. The spread step
    # needs the true LTP as its midpoint, not the chosen fill price.
    raw_ltp = ltp

    market_fill = (
        order.order_type == OrderType.MARKET
        and str(getattr(order, "close_reason", "") or "") not in ("SL_HIT", "TP_HIT")
        and not (force_fill_price is not None and force_fill_price > 0)
    )
    # Exits are never refused: a user (or the risk enforcer) must always be
    # able to flatten. They still get Fyers when it is in range.
    may_refuse = market_fill and not getattr(order, "is_squareoff", False)
    token = order.instrument.token

    quote: dict[str, Any] = {}
    try:
        quote = await market_data_service.get_quote(token)
    except Exception:
        logger.exception("matching_engine_quote_fetch_failed")

    def _take_ltp(q: dict[str, Any]) -> None:
        """A refreshed quote moves the reference LTP with it."""
        nonlocal ltp, raw_ltp
        try:
            v = to_decimal(q.get("ltp") or 0)
        except Exception:  # noqa: BLE001
            return
        if v > 0:
            ltp = raw_ltp = v

    # FRESH-PRICE CHECK, step 1: a quote the exchange stamped more than 2 s ago
    # is replaced by one built from the newest tick when this worker holds it.
    # On 30 Dec 2026 fills landed on quotes 2.4-6.7 s old while the feed
    # leader's 1 s loop ran 2-6 s behind (PRESTIGE 1,694.70, market 1,703.50).
    if may_refuse and not _is_fresh(quote):
        newer = await _newest_quote(token)
        if newer is not None:
            quote = newer
            _take_ltp(quote)

    def _book(q: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
        """(bid, ask) from a quote; both None when missing or crossed."""
        try:
            bid_raw = q.get("bid")
            ask_raw = q.get("ask")
            b = to_decimal(bid_raw) if bid_raw not in (None, 0, "0") else None
            a = to_decimal(ask_raw) if ask_raw not in (None, 0, "0") else None
        except Exception:  # noqa: BLE001
            logger.exception("matching_engine_quote_parse_failed")
            return None, None
        # ── Crossed-quote guard (anti-arbitrage) ─────────────────────────
        # A BUY fills at the ask and a SELL at the bid, which is only sound
        # while the quote is valid — ask >= bid. A stale or mis-merged tick
        # (most often in the seconds around an exchange close/auction, or when
        # bid comes from one snapshot and ask from another) can invert them so
        # that bid > ask. On a crossed quote the two sides point the WRONG way:
        # the user buys at the LOW ask and sells at the HIGH bid in the same
        # instant, so a round-trip is risk-free profit. Left open, a frozen
        # crossed quote can simply be hammered — buy, sell, repeat — until it
        # clears. (Incident: feed froze at bid 1352 / ask 1273.40 against a real
        # price near 1313; one account round-tripped 100-500 qty for ~2 minutes
        # and booked ~99,000 risk-free.)
        #
        # STRICTLY greater-than: bid == ask is a LOCKED quote, which is perfectly
        # normal in a thin book and is what several of our feeds emit when they
        # set bid = ask = ltp. Using >= here would throw away almost every quote.
        #
        # Discard BOTH sides, not one: leaving either in place still lets the
        # round-trip come out lopsided. With both gone, `live_side` is None, the
        # fill falls through to LTP, and BUY and SELL both transact at that SAME
        # single value — so the round-trip nets ~0 before charges. The
        # expected-price slippage cap below also re-references LTP for the same
        # reason (`reference = live_side or ltp`), so a client that tampers its
        # expected price to the crossed value can no longer show 0% deviation.
        if is_crossed_quote(b, a):
            logger.warning(
                "matching_engine_crossed_quote_discarded",
                extra={
                    "symbol": getattr(order.instrument, "symbol", None),
                    "token": getattr(order.instrument, "token", None),
                    "bid": str(b),
                    "ask": str(a),
                    "ltp": str(ltp),
                    "user_id": str(getattr(order, "user_id", "")),
                },
            )
            return None, None
        return b, a

    def _close_side(b: Decimal | None, a: Decimal | None) -> Decimal | None:
        """The live close-side price for this action."""
        if order.action == OrderAction.BUY:
            return a if (a is not None and a > 0) else None
        return b if (b is not None and b > 0) else None

    async def _with_fyers(b, a, side):
        """(button, fyers) for this book. The fresher market: Fyers' quote from
        the moment of placement, when it is there and sane (see
        `_fyers_live_side`). Admin "Manual" prices below still win over it.
        Compared against the clicked button price when there is one (see
        `_button_price`), else ours, else our LTP when the bid/ask is gone, so
        Fyers can't hand the client a better price."""
        btn = _button_price(order.action, expected_price, b, a, side) if market_fill else None
        try:
            fy = await _fyers_live_side(
                fyers_task, order.action, btn or side or (ltp if ltp and ltp > 0 else None)
            )
        except FyersFarOffError:
            fy = None
            if may_refuse:
                raise OrderRejectedError(
                    "The price moved sharply while the order was being placed. "
                    "Please check the price and try again.",
                    code="PRICE_MOVED",
                ) from None
        return btn, fy

    bid, ask = _book(quote)
    live_side = _close_side(bid, ask)
    button, _fy = await _with_fyers(bid, ask, live_side)

    # FRESH-PRICE CHECK, step 2: still stale and Fyers could not price it.
    # Wait up to FILL_FRESH_WAIT_SEC for a fresh quote and fill on that; only
    # if none arrives is the order refused (31 Dec 2026, client: no on/off
    # switch, so refuse as rarely as possible).
    if may_refuse and _fy is None and not _is_fresh(quote):
        _age = _quote_age_sec(quote)
        fresh = await _wait_for_fresh_quote(token)
        if fresh is None:
            logger.warning(
                "matching_engine_stale_quote_refused",
                extra={
                    "symbol": getattr(order.instrument, "symbol", None),
                    "age_sec": round(_age or 0, 1),
                    "user_id": str(getattr(order, "user_id", "")),
                },
            )
            raise OrderRejectedError(
                "The price is updating. Please try again in a moment.",
                code="STALE_PRICE",
            )
        logger.info(
            "matching_engine_stale_quote_refreshed",
            extra={"symbol": getattr(order.instrument, "symbol", None), "age_sec": round(_age or 0, 1)},
        )
        quote = fresh
        _take_ltp(quote)
        bid, ask = _book(quote)
        live_side = _close_side(bid, ask)
        button, _fy = await _with_fyers(bid, ask, live_side)

    if button is not None:
        live_side = _fy or button
    elif _fy is not None:
        live_side = _fy
    # After any refresh above, so the LTP fallback is the fresh one too.
    fill_price = ltp

    # Admin "Manual" entry — an operator-supplied fill price that must be
    # honoured EXACTLY. No slippage cap, no live-side override: the admin
    # Market-Watch "Manual" order books the position at this negotiated
    # price and PnL accrues from it. Still subject to the zero/negative
    # sanity guard below.
    SLIPPAGE_CAP = Decimal("0.01")  # 1 %
    if force_fill_price is not None and force_fill_price > 0:
        fill_price = force_fill_price
    # Prefer the client-supplied expected price when it's within 1% of the
    # current live side — that keeps ENTRY identical to what the order
    # panel was showing, and the cap blocks any browser-side tampering.
    elif expected_price is not None and expected_price > 0:
        reference = live_side or ltp
        if reference and reference > 0:
            deviation = abs(expected_price - reference) / reference
            if deviation <= SLIPPAGE_CAP:
                fill_price = expected_price
                # ...but a MARKET order fills AT the market. The panel's price
                # can be a second old, and inside the 1 % cap it moved money
                # both ways: 28 Oct a SILVERM buy booked the screen's 196,603
                # over a 196,530 ask (against the client); the other way, a
                # stale or hand-edited screen price is a free 1 % for the
                # client (about 1,200 a unit on gold). The live side decides;
                # since 7 Dec that is the clicked button price, bounded by our
                # book and moved by Fyers only in the broker's favour (above).
                # SL / TP closes keep their exact trigger (operator decision).
                if order.order_type == OrderType.MARKET and str(
                    getattr(order, "close_reason", "") or ""
                ) not in ("SL_HIT", "TP_HIT") and live_side is not None:
                    fill_price = live_side
            else:
                fill_price = live_side or ltp
                logger.warning(
                    "matching_engine_expected_price_outside_cap",
                    extra={
                        "expected": str(expected_price),
                        "reference": str(reference),
                        "deviation_pct": float(deviation) * 100,
                    },
                )
        else:
            fill_price = expected_price
    elif live_side is not None:
        fill_price = live_side
    # else: keep ltp fallback

    fill_price = quantize_money(fill_price)

    # ── Sanity guard: NEVER fill at zero / negative ──────────────────
    # If the upstream feed is down (Zerodha WS dropped + REST timing
    # out, Infoway tick stale) get_ltp can return 0 and bid/ask are
    # filtered out above when they're 0. Without this guard a market
    # SELL would execute at 🪙0.00 — operator-reported: an MCX position
    # avg 🪙8631 closed at 🪙0 booked −🪙17 lakh realised loss from a
    # single 100-lot exit, purely because the LTP feed flatlined for
    # ~3 minutes during a Zerodha auto-login window.
    #
    # SQUAREOFF EXCEPTION: for closing / squareoff orders, try the Redis
    # last_ltp before hard-blocking. A momentary Infoway feed gap on CDS
    # instruments (XAUUSD, XAGUSD) can last 30–90 s while the WS
    # reconnects. Blocking the close traps the user in the position and
    # leaves the PENDING order stuck in the Orders tab. last_ltp is capped
    # at a week TTL so it's always a real recent price, never fabricated.
    if fill_price is None or fill_price <= Decimal("0"):
        _used_last_ltp = False
        # OPENING orders get the same fallback when the platform is configured
        # to trade at the last known price.
        #
        # `ALLOW_TRADE_AT_LAST_PRICE` already lets an open SKIP the market-hours
        # gate, but the guard below still refused it a price, so after the NSE
        # bell every new order came back "Market data feed is stale" - the
        # operator's "after 3:30 it is not taking any trades". The feed stops
        # ticking at 15:30 and `mdlive` lapses ~30 s later; Market Control was
        # holding the window open to 15:40 with nothing to fill against.
        #
        # Safe only because `mdlast` is now written on every tick alongside
        # `mdlive` (it used to freeze for DAYS once a token was served from the
        # mirror, which is what produced the EICHERMOT wrong-price report). It
        # is at worst one tick old.
        #
        # The real danger this guard exists for is untouched: filling at ZERO.
        # An MCX position at avg 8631 once closed at 0 and booked -17 lakh when
        # the feed flatlined. `mdlast` is a real recent price or nothing.
        #
        # And a genuinely DEAD feed still cannot open: `order_validator`'s
        # Zerodha-connectivity gate blocks an open when the broker is
        # disconnected or logged out, which is a different thing from the market
        # merely being shut.
        try:
            from app.core.config import settings as _cfg

            _allow_last = bool(getattr(_cfg, "ALLOW_TRADE_AT_LAST_PRICE", False))
        except Exception:  # noqa: BLE001
            _allow_last = False
        if order.is_squareoff or _allow_last:
            try:
                from app.core.redis_client import cache_get as _cg
                _last = await _cg(f"mdlast:{order.instrument.token}")
                _last_val = to_decimal(_last.get("ltp") or 0) if _last else Decimal(0)
                if _last_val > 0:
                    fill_price = quantize_money(_last_val)
                    ltp = fill_price
                    _used_last_ltp = True
                    logger.warning(
                        "matching_engine_used_last_ltp",
                        extra={
                            "order_id": str(order.id),
                            "symbol": order.instrument.symbol,
                            "last_ltp": str(fill_price),
                            "is_squareoff": bool(order.is_squareoff),
                        },
                    )
            except Exception:
                pass
        if not _used_last_ltp and (fill_price is None or fill_price <= Decimal("0")):
            logger.error(
                "matching_engine_zero_price_blocked",
                extra={
                    "order_id": str(order.id),
                    "user_id": str(order.user_id),
                    "token": order.instrument.token,
                    "symbol": order.instrument.symbol,
                    "ltp_raw": str(ltp),
                    "bid": str(bid) if bid is not None else None,
                    "ask": str(ask) if ask is not None else None,
                },
            )
            raise OrderRejectedError(
                "Market data feed is stale (price unavailable). "
                "Please retry in a few seconds.",
                code="STALE_FEED",
            )

    ltp = fill_price  # downstream uses `ltp` as the executed price
    # The market price the fill is based on, before the broker spread markup
    # below may move it. Stored on the Trade for the Fyers price check.
    market_fill_price = fill_price

    # ── Netting settings (reuse from validator when available) ────────
    if cached_netting is not None:
        netting_resolved = cached_netting
    else:
        instr_ref = order.instrument
        option_type = None
        if "OPTION" in (instr_ref.segment or "").upper():
            sym = (instr_ref.symbol or "").upper()
            if sym.endswith("CE"):
                option_type = "CE"
            elif sym.endswith("PE"):
                option_type = "PE"
        netting_resolved = await netting_service.get_effective_settings(
            order.user_id,
            instr_ref.segment,
            action=order.action.value if hasattr(order.action, "value") else str(order.action),
            option_type=option_type,
            product_type=order.product_type.value if hasattr(order.product_type, "value") else str(order.product_type),
            symbol=instr_ref.symbol,
        )

    # ── Per-pool broker spread (execution markup) ─────────────────────
    # The live market-data feed (`/ws/marketdata`) is a single PUBLIC
    # broadcast, so it can't carry a per-admin spread — a spread an admin
    # sets on Segment Settings never reached their pool's fills (only the
    # platform/super-admin spread, applied globally in
    # market_data_service._apply_admin_spread, ever took effect). Apply it
    # HERE instead: `netting_resolved` came from get_effective_settings,
    # which already walks the USER → SUB-ADMIN → BROKER → SUPER-ADMIN →
    # base cascade, so `spread_pips` here is THIS user's pool's spread.
    # Mark the fill up by half-spread on the taken side (mirrors the
    # fixed/floating math in _apply_admin_spread). Skipped for non-MARKET
    # fills (LIMIT / SL-M book at the user's own price) and admin Manual
    # orders (force_fill_price is the exact negotiated price).
    #
    # ALSO skipped for SL_HIT / TP_HIT bracket fires. The risk-enforcer
    # passes the user's exact stop/target as `expected_price`, so `fill_price`
    # above already equals the trigger the user set. Without this guard the
    # spread step below would overwrite it with raw_ltp±half, re-introducing
    # the slippage the bracket is meant to eliminate — the user's complaint
    # that "SL set kiya wahan close nahi hua, upar/niche ho gaya". Operator
    # decision (2026-06-23): SL/TP must exit at EXACTLY the set price even
    # though the broker forgoes its half-spread markup on these closes. Stop-
    # out / manual / ordinary market fills are unaffected and still get spread.
    _exact_close = str(getattr(order, "close_reason", "") or "") in ("SL_HIT", "TP_HIT")
    if (
        order.order_type == OrderType.MARKET
        and not (force_fill_price is not None and force_fill_price > 0)
        and not _exact_close
    ):
        seg_settings = netting_resolved.get("settings", {}) if netting_resolved else {}
        try:
            spread_pips = to_decimal(seg_settings.get("spread_pips") or 0)
        except Exception:
            spread_pips = Decimal(0)
        spread_mode = str(seg_settings.get("spread_type") or "fixed").lower()
        if spread_pips > 0 and raw_ltp is not None and raw_ltp > 0:
            half = spread_pips / Decimal(2)
            has_book = bid is not None and ask is not None and bid > 0 and ask > 0
            live_spread = (ask - bid) if has_book else Decimal(0)
            if spread_mode != "floating" or live_spread < spread_pips:
                # Fixed: ignore the exchange spread entirely (broker markup).
                # Floating: widen to the configured minimum when the live
                # book is tighter than that minimum.
                spread_side = (
                    raw_ltp + half if order.action == OrderAction.BUY else raw_ltp - half
                )
            else:
                # Floating with a wide-enough live book: keep the real side.
                spread_side = ask if order.action == OrderAction.BUY else bid
            spread_side = quantize_money(spread_side)
            # Safety cap: a mis-keyed spread (e.g. a fat-finger 50000) must
            # NEVER book a wildly off-market fill — that is exactly how the
            # GOLD 🪙1.38 cr phantom profit happened. Beyond 20 % of LTP,
            # treat the spread as misconfigured and leave the fill untouched.
            if spread_side > 0 and abs(spread_side - raw_ltp) <= raw_ltp * Decimal("0.20"):
                fill_price = spread_side
                ltp = fill_price  # keep charges / notional / trade row in sync
            else:
                logger.warning(
                    "matching_engine_spread_out_of_band_skipped",
                    extra={
                        "order_id": str(order.id),
                        "raw_ltp": str(raw_ltp),
                        "spread_pips": str(spread_pips),
                        "side_price": str(spread_side),
                    },
                )

    # ── Existing-position lookup first (needed to classify the fill as
    #    opening vs closing — `charge_on` gates brokerage on one or both).
    existing_pos = await Position.find_one(
        Position.user_id == order.user_id,
        Position.instrument.token == order.instrument.token,
        Position.product_type == order.product_type,
        Position.status == PositionStatus.OPEN,
    )
    old_pos_margin = to_decimal(existing_pos.margin_used) if existing_pos else Decimal(0)

    # Classify: this fill is "closing" if it pushes the position toward 0
    # (BUY against a short, SELL against a long). A fresh open or same-side
    # pyramid is "opening". Partial-close / flip cases still count as
    # closing for brokerage gating — the position service realizes the
    # closed portion separately, and the admin's `charge_on` is per-leg
    # not per-share. Without an existing position the fill is always
    # opening (you can't close what you don't have).
    is_closing = False
    if existing_pos is not None:
        cur_qty = to_decimal(existing_pos.quantity)
        if cur_qty > 0 and order.action == OrderAction.SELL:
            is_closing = True
        elif cur_qty < 0 and order.action == OrderAction.BUY:
            is_closing = True

    charge_on = (
        netting_resolved.get("settings", {}).get("charge_on")
        if netting_resolved
        else None
    )
    charges = await brokerage_calculator.calculate(
        segment_type=order.instrument.segment,
        action=order.action,
        product_type=order.product_type,
        qty=order.quantity,
        price=ltp,
        lot_size=order.instrument.lot_size,
        netting_override=netting_resolved.get("settings"),
        is_closing=is_closing,
        charge_on=charge_on,
    )

    # ── Build Trade + update Order (CPU, no I/O) ─────────────────────
    qty_dec = to_decimal(order.quantity)
    notional = quantize_money(ltp * qty_dec)

    # Compute realized P&L in INR for closing legs and freeze it on the
    # trade row. Uses the existing position's avg_price, the fill price,
    # and the USD/INR rate as of NOW (snapshotted — never recomputed).
    # Closing-leg brokerage is folded into `pnl_inr_dec` so the History
    # tab's P&L column shows the user's true net cost (raw P&L − close
    # brokerage), matching the user's mental model "close brokerage 20 +
    # P&L −20 → total loss −40". `raw_pnl_inr_dec` keeps the un-folded
    # raw realized PnL for the WALLET adjustment, because the closing-
    # leg brokerage is already debited separately via the CHARGES line
    # below — using `pnl_inr_dec` there would double-charge it (debiting
    # the close brokerage once via CHARGES and again folded into PNL).
    # Opening fills leave both = None.
    pnl_inr_dec: Decimal | None = None
    raw_pnl_inr_dec: Decimal | None = None
    if is_closing and existing_pos is not None:
        cur_qty = to_decimal(existing_pos.quantity)
        avg = to_decimal(existing_pos.avg_price)
        closed_qty = min(abs(cur_qty), qty_dec)
        sign = Decimal(1) if cur_qty > 0 else Decimal(-1)
        raw_realized = (ltp - avg) * closed_qty * sign
        if market_data_service.is_usd_quoted_segment(order.instrument.segment):
            fx = to_decimal(market_data_service.get_usd_inr_rate())
            raw_realized = raw_realized * fx
        raw_pnl_inr_dec = quantize_money(raw_realized)
        pnl_inr_dec = quantize_money(raw_realized - to_decimal(charges.brokerage))

    trade = Trade(
        trade_number=_trade_number(),
        order_id=order.id,  # type: ignore[arg-type]
        user_id=order.user_id,
        instrument=order.instrument,
        action=order.action,
        product_type=order.product_type,
        quantity=order.quantity,
        price=Decimal128(str(ltp)),
        market_price=Decimal128(str(market_fill_price)) if market_fill_price else None,
        value=Decimal128(str(notional)),
        brokerage=Decimal128(str(charges.brokerage)),
        total_charges=Decimal128(str(charges.total)),
        net_amount=Decimal128(
            str(quantize_money(notional + (charges.total if order.action == OrderAction.SELL else -charges.total)))
        ),
        pnl_inr=Decimal128(str(pnl_inr_dec)) if pnl_inr_dec is not None else None,
    )
    order.filled_quantity += order.quantity
    order.pending_quantity = max(0, order.quantity - order.filled_quantity)
    order.average_price = Decimal128(str(ltp))
    order.brokerage = Decimal128(str(charges.brokerage))
    order.other_charges = Decimal128(
        str(quantize_money(charges.total - charges.brokerage))
    )
    order.status = OrderStatus.EXECUTED
    order.executed_at = now_utc()

    # ── Persist trade + order in parallel (independent writes) ────────
    await asyncio.gather(trade.insert(), order.save())

    # ── Update position ──────────────────────────────────────────────
    sl_dec = to_decimal(order.bracket_stop_loss) if order.bracket_stop_loss is not None else None
    tp_dec = to_decimal(order.bracket_target) if order.bracket_target is not None else None
    pos = await position_service.apply_fill(
        user_id=order.user_id,
        instrument=order.instrument,
        segment_type=order.instrument.segment,
        action=order.action,
        product_type=order.product_type,
        quantity=order.quantity,
        price=ltp,
        margin_used=to_decimal(order.margin_blocked),
        stop_loss=sl_dec,
        target=tp_dec,
        is_demo=bool(getattr(order, "is_demo", False)),
        margin_pledge=to_decimal(getattr(order, "margin_pledge", None) or 0),
        is_pledge=bool(getattr(order, "is_pledge", False)),
    )

    # ── P&L sharing WS notify on Position close ──────────────────────
    # When this fill flattened the position (FIFO match on opposite side
    # cleared quantity to 0), `apply_fill` flipped status to CLOSED and
    # already persisted. Best-effort WS notify so admin P&L sharing
    # dashboards refresh in real-time. Fire-and-forget — never block
    # trade execution on a Redis hiccup or missing-broker lookup.
    if pos is not None and pos.status == PositionStatus.CLOSED and pos.user_id is not None:
        # Best-effort WS notify so admin P&L-sharing dashboards refresh. The
        # ENTIRE block is wrapped so a hiccup here can NEVER break the close
        # (a missing import / Redis blip must not fail the trade). Scheduled
        # as a background task so it doesn't add a DB read + publish loop to
        # the close hot path — but if scheduling itself fails we just skip it.
        try:
            _closed_user_id = pos.user_id

            async def _notify_pnl_sharing() -> None:
                from app.models.user import User
                from app.services.pnl_sharing_service import publish_pnl_sharing_update

                _u = await User.get(_closed_user_id)
                if _u is None:
                    return
                ancestors = list(_u.broker_ancestry or [])
                if (
                    _u.assigned_broker_id is not None
                    and _u.assigned_broker_id not in ancestors
                ):
                    ancestors.append(_u.assigned_broker_id)
                await asyncio.gather(
                    *[publish_pnl_sharing_update(a) for a in ancestors],
                    return_exceptions=True,
                )

            try:
                from app.utils.background import fire_and_forget

                fire_and_forget(_notify_pnl_sharing(), label="pnl_sharing_ws")
            except Exception:
                # No background helper available / scheduling failed — fall
                # back to a bare task so the notify still fires; never raise.
                asyncio.create_task(_notify_pnl_sharing())
        except Exception:
            logger.exception("pnl_sharing_ws_publish_failed")

    # ── Wallet adjustments — B-book / CFD model ──────────────────────
    # In a B-book broker the user never actually receives the notional
    # value of the underlying asset on a SELL — they only realize the
    # price-difference P&L on close. So the wallet only moves by:
    #   • margin block on open (handled inside position_service.apply_fill
    #     via wallet_service.block_margin when margin_used grows)
    #   • margin release on close (when margin_used shrinks)
    #   • charges (brokerage + taxes, always a debit)
    #   • realized P&L (signed: + on profit, − on loss; ONLY on closing legs)
    #
    # The previous version unconditionally credited `ltp × quantity` on
    # every SELL order, which (a) was the wrong economic model for a
    # B-book broker and (b) credited USD notional as INR on USD-quoted
    # instruments like BTCUSD/XAUUSD — that's the bug that ballooned
    # wallets by the underlying's notional on every open-SELL.
    new_pos_margin = to_decimal(pos.margin_used)
    freed_margin = old_pos_margin - new_pos_margin
    if freed_margin > 0:
        await wallet_router.release_margin(order.user_id, order.instrument.segment, freed_margin)

    await wallet_router.adjust(
        order.user_id,
        order.instrument.segment,
        -charges.total,
        transaction_type=TransactionType.CHARGES,
        narration=f"Charges for {order.action.value} {order.instrument.symbol} x{order.quantity}",
        reference_type="ORDER",
        reference_id=str(order.id),
    )

    # Realized P&L (signed, INR, already FX-converted for USD segments
    # at line ~200) — credited on closing fills only. Uses `raw_pnl_inr_dec`
    # (NOT the brokerage-folded `pnl_inr_dec`) because the closing-leg
    # brokerage is already debited separately via the CHARGES line above —
    # using `pnl_inr_dec` here would double-debit it. `pnl_inr_dec` is
    # kept only for `Trade.pnl_inr` (History tab display).
    if raw_pnl_inr_dec is not None and raw_pnl_inr_dec != 0:
        pnl_narration = (
            f"Realized {'profit' if raw_pnl_inr_dec > 0 else 'loss'} "
            f"on {order.instrument.symbol} close"
        )
        try:
            await wallet_router.adjust(
                order.user_id,
                order.instrument.segment,
                raw_pnl_inr_dec,
                transaction_type=TransactionType.PNL,
                narration=pnl_narration,
                reference_type="ORDER",
                reference_id=str(order.id),
            )
        except InsufficientFundsError:
            # Forced-close path (risk_enforcer stop-out, auto-squareoff): the
            # position MUST close even if the realized loss exceeds available
            # balance + credit_limit. Fall back to `force_debit` which debits
            # what we can and books the overflow to `settlement_outstanding`.
            # Voluntary user closes (`is_squareoff` falsy) keep raising so the
            # user can't silently rack up dues from their own actions.
            if getattr(order, "is_squareoff", False) and raw_pnl_inr_dec < 0:
                await wallet_router.force_debit(
                    order.user_id,
                    order.instrument.segment,
                    -raw_pnl_inr_dec,
                    transaction_type=TransactionType.PNL,
                    narration=f"{pnl_narration} (stop-out: shortfall booked to outstanding)",
                    reference_type="ORDER",
                    reference_id=str(order.id),
                )
            else:
                raise

    # ── Trading referral (Part C): pay the referred user's referrer a % of
    # the close-leg brokerage. Best-effort — a referral failure must NEVER
    # break a trade close (mirrors how games commission is isolated).
    if is_closing and to_decimal(charges.brokerage) > 0:
        try:
            from app.services import referral_service

            await referral_service.credit_referral_trading_reward(
                order.user_id, charges.brokerage, str(trade.id), order.instrument.segment
            )
        except Exception:  # noqa: BLE001
            logger.exception("trading_referral_hook_failed order=%s", getattr(order, "id", None))

    # ── Patti (Part E.4): cascade the trade's house result up the admin
    # hierarchy for PATTI-ENABLED subtrees (opt-in, SA-funded, wrapped so it
    # can never break a close). Only on closing legs (realized P&L exists).
    if is_closing and raw_pnl_inr_dec is not None:
        try:
            from app.models.user import User
            from app.services import patti_service

            _u = await User.get(order.user_id)
            if _u is not None:
                await patti_service.distribute_patti_on_close(
                    _u, raw_pnl_inr_dec, charges.brokerage, order.instrument.segment, str(trade.id)
                )
        except Exception:  # noqa: BLE001
            logger.exception("patti_hook_failed order=%s", getattr(order, "id", None))

    # ── Admin-book model (Phase 1): per-trade real-money SA↔admin settlement.
    # FLAG-GATED (default OFF → no-op). Runs on BOTH legs: the CLOSE leg books
    # the realized house P&L + its brokerage; the OPEN leg books its OWN
    # brokerage (no P&L yet) — the user pays brokerage on the opening trade too
    # (charge_on = open/both), so a fixed / pass-through / % admin must collect
    # on BOTH legs, not only close. P&L is only ever booked on the close leg.
    # Idempotent per trade.id (open and close are distinct trades). Wrapped so
    # it can never break a fill.
    _book_pnl = raw_pnl_inr_dec if (is_closing and raw_pnl_inr_dec is not None) else to_decimal(0)
    if to_decimal(charges.brokerage) > 0 or _book_pnl != to_decimal(0):
        try:
            from app.models.user import User
            from app.services import admin_book_service

            _ub = await User.get(order.user_id)
            if _ub is not None:
                # Turnover (trade value) + lots for a fixed-brokerage admin's
                # per-lot / per-crore skim. Best-effort — 0 if unavailable.
                try:
                    _lot_size = int(getattr(order.instrument, "lot_size", 0) or 0) or 1
                    _turnover = to_decimal(getattr(trade, "value", 0) or 0)
                    _lots = abs(to_decimal(order.quantity)) / to_decimal(_lot_size)
                except Exception:
                    _turnover, _lots = None, None
                # Option side + action for the broker-markup cascade (per-lot rate
                # per node is resolved for this option/side).
                _sym = (getattr(order.instrument, "symbol", "") or "").upper()
                _otype = "CE" if _sym.endswith("CE") else "PE" if _sym.endswith("PE") else None
                _act = getattr(order.action, "value", None) or str(order.action)
                await admin_book_service.distribute_on_close(
                    _ub, _book_pnl, charges.brokerage, order.instrument.segment,
                    str(trade.id), order_id=str(order.id),
                    instrument_symbol=order.instrument.symbol,
                    turnover=_turnover, lots=_lots,
                    option_type=_otype, action=_act,
                )
        except Exception:  # noqa: BLE001
            logger.exception("admin_book_hook_failed order=%s", getattr(order, "id", None))

    return trade


async def cancel_order(order: Order, *, reason: str | None = None) -> Order:
    if order.status not in (OrderStatus.PENDING, OrderStatus.OPEN, OrderStatus.PARTIAL):
        return order
    order.status = OrderStatus.CANCELLED
    order.cancelled_at = now_utc()
    order.rejection_reason = reason
    await order.save()
    # Release any margin that had been blocked
    if to_decimal(order.margin_blocked) > 0:
        await wallet_router.release_margin(order.user_id, order.instrument.segment, to_decimal(order.margin_blocked))
    return order


# ── Midnight sweep: cancel every resting order ───────────────────────
# Operator rule: a resting order must not outlive the day it was placed in.
# Orders were sitting in Pending across days (placed 20 Aug, still OPEN on
# 21 Aug), so a stale price from yesterday could still fire against today's
# market. At 00:00 IST everything still resting is cancelled.
#
# Only ORDERS. The SL/TP attached to an OPEN POSITION is deliberately left
# alone: clearing those would strip the stop off a carried position and leave
# it running unprotected overnight, which is the opposite of safe.

_last_eod_cancel_day: str | None = None


async def cancel_all_resting_orders(reason: str = "EOD_AUTO_CANCEL") -> dict[str, int]:
    """Cancel every order still resting. Returns {"cancelled": n, "failed": n}.

    Goes through `cancel_order`, so each one releases its blocked margin and
    the call is idempotent — an order that filled a moment earlier is already
    out of a cancellable state and is skipped rather than double-handled.
    """
    rows = await Order.find(
        {"status": {"$in": [
            OrderStatus.OPEN.value,
            OrderStatus.PENDING.value,
            OrderStatus.PARTIAL.value,
        ]}}
    ).to_list()
    cancelled = failed = 0
    for o in rows:
        try:
            await cancel_order(o, reason=reason)
            cancelled += 1
        except Exception:  # noqa: BLE001 — one bad order must not stop the sweep
            failed += 1
            logger.exception("eod_cancel_failed", extra={"order_id": str(o.id)})
    if cancelled or failed:
        logger.info("eod_orders_cancelled", extra={"cancelled": cancelled, "failed": failed})
    return {"cancelled": cancelled, "failed": failed}


async def eod_cancel_loop(interval_sec: float = 60.0) -> None:
    """Wake every minute; at 00:00 IST cancel everything still resting.

    Once per IST day via `_last_eod_cancel_day`, so a drifting sleep or a
    restart just after midnight cannot double-run it — and a restart BEFORE
    the day's sweep still catches it late rather than skipping the day.
    """
    global _last_eod_cancel_day
    from app.utils.time_utils import now_ist

    logger.info("eod_cancel_loop_started")
    while True:
        try:
            now = now_ist()
            day_key = now.strftime("%Y%m%d")
            if _last_eod_cancel_day != day_key and now.hour == 0:
                summary = await cancel_all_resting_orders()
                _last_eod_cancel_day = day_key
                logger.info("eod_cancel_swept", extra={"day": day_key, **summary})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — never let the loop die
            logger.exception("eod_cancel_loop_iteration_failed")
        await asyncio.sleep(interval_sec)


# ── Pending-order poller ─────────────────────────────────────────────
# Walks every parked LIMIT / SL-M order every tick and fires the ones whose
# trigger condition is met. Started once from the FastAPI lifespan.

_poller_running: bool = False


def _should_fill(order_type: OrderType, action: OrderAction, ltp: Decimal,
                 limit_price: Decimal, trigger_price: Decimal,
                 day_high: Decimal | None = None,
                 day_low: Decimal | None = None,
                 ref_high: Decimal | None = None,
                 ref_low: Decimal | None = None) -> bool:
    """LIMIT BUY  fills when LTP ≤ limit  (we get our price or better)
       LIMIT SELL fills when LTP ≥ limit
       SL-M  BUY  fills when LTP ≥ trigger (stop-buy / break-out)
       SL-M  SELL fills when LTP ≤ trigger (stop-loss exit)

    DAY-EXTREME FALLBACK (`day_high` / `day_low`): the LTP the 100 ms poller
    reads can MISS a level the market actually traded through — a thin "inside"
    print, or the printed LTP gapping past the level between two poll passes.
    The session extreme is the source of truth for "did price touch this
    level": an upward level (SELL-limit / BUY-stop) is hit once `day_high`
    reaches it; a downward level (BUY-limit / SELL-stop) once `day_low` reaches
    it. Operator example: TP SELL 468 stayed pending after the tape made a new
    high of 468.25 because no 468+ LTP tick ever printed on the feed.

    SAFE AGAINST STALE EXTREMES — via the order's OWN watermark, not a toggle.

    This used to lean on `order_validator.day_range_block` to guarantee a
    resting level was outside [day_low, day_high] when accepted. That toggle is
    per-segment and was off, so the fallback fired on extremes made HOURS
    BEFORE the order existed: a BUY LIMIT parked under a low the day had
    already printed filled the instant it was accepted, at a price the market
    had long left. 23 of 28 fires in production were this, and it was being
    farmed — DIVISLAB BUY LIMIT 9200.25 filled with the tape at 9308.

    So the extreme has to have moved BEYOND where it stood when the order was
    parked (`ref_high` / `ref_low`, stamped by `order_service._range_ref`):

        downward level -> level < ref_low  AND day_low  <= level
        upward   level -> level > ref_high AND day_high >= level

    A level resting INSIDE the range at placement can therefore never fire on
    the fallback — only on a real LTP cross, which is exactly right. An order
    with no watermark (parked before this shipped, or a cold token) keeps the
    LTP-only rule.
    """
    dh = day_high if (day_high is not None and day_high > 0) else None
    dl = day_low if (day_low is not None and day_low > 0) else None

    def broke_up(level: Decimal) -> bool:
        """The session made a NEW high that reached an upward level."""
        return dh is not None and ref_high is not None and level > ref_high and dh >= level

    def broke_down(level: Decimal) -> bool:
        return dl is not None and ref_low is not None and level < ref_low and dl <= level

    if order_type == OrderType.LIMIT:
        if limit_price <= 0:
            return False
        if action == OrderAction.BUY:
            return ltp <= limit_price or broke_down(limit_price)
        return ltp >= limit_price or broke_up(limit_price)
    if order_type == OrderType.SL_M:
        if trigger_price <= 0:
            return False
        if action == OrderAction.BUY:
            return ltp >= trigger_price or broke_up(trigger_price)
        return ltp <= trigger_price or broke_down(trigger_price)
    return False


def would_fill_now(
    order_type: OrderType,
    action: OrderAction,
    ltp: Decimal,
    limit_price: Decimal,
    trigger_price: Decimal,
) -> bool:
    """Would this resting level fill against the CURRENT price, right now?

    The plain price rule only — no day-extreme fallback, because this answers
    "is this level already through the market", not "did the session reach it".
    """
    return _should_fill(order_type, action, ltp, limit_price, trigger_price)


async def resting_order_closed_gate(rows: list[Any]) -> Callable[[Any], bool]:
    """`closed(order)` -> True when a resting order's market is shut right now.

    Reads the holiday calendar, special sessions and Market Control once for
    the whole batch. Shared by the pending-order poller and the Fyers
    missed-fill check, so both agree on when a LIMIT / SL-M may fill.
    """
    # Market-closed gate — mirror of the risk_enforcer one. The poller
    # ticks even when the exchange is shut, but the cached LTP is the
    # last open-market tick. Firing a LIMIT / SL-M against that stale
    # value books a phantom fill at a price nobody traded at — the same
    # class of bug as auto-firing brackets after close. Skip orders whose
    # segment is past close; let them sit until reopen.
    from app.utils.time_utils import (
        is_after_close,
        is_before_open,
        is_weekend,
        now_ist as _now_ist_pend,
    )

    _now_pend = _now_ist_pend()
    _is_weekend_pend = is_weekend(_now_pend.date())

    # The admin's holiday calendar, read once per pass (cached per worker).
    # A resting exit — a SELL LIMIT or SL on a long — is a user close, and
    # users cannot close on a holiday; nor should an opening order fill
    # against the previous session's frozen LTP.
    from app.services import holiday_service

    _nse_holiday_pend = await holiday_service.is_market_holiday("NSE", _now_pend.date())
    _mcx_holiday_pend = await holiday_service.is_market_holiday("MCX", _now_pend.date())
    _ss_pend = {
        ex: await holiday_service.special_session(ex, _now_pend.date()) for ex in ("NSE", "MCX")
    }
    # Super-admin Market Control per admin row, read once per pass (30 s cache).
    from app.services import netting_service as _ns
    from app.services.market_control_service import market_control_open

    def _mc_row(o) -> str | None:
        seg = getattr(o.instrument, "segment", None)
        return _ns._seg_name_for(str(seg), getattr(o.instrument, "symbol", None)) if seg else None

    _mc_pend: dict[str | None, bool | None] = {}
    for o in rows:
        r = _mc_row(o)
        if r not in _mc_pend:
            _mc_pend[r] = await market_control_open(r)

    def _order_segment_closed(seg: str | None, mc_open: bool | None = None) -> bool:
        if not seg:
            return False
        # A special session (Muhurat) is the day's only session, weekend or not.
        _ss = _ss_pend.get(holiday_service.exchange_for_segment(seg))
        if _ss is not None:
            return holiday_service.session_closed(_ss, _now_pend)
        if _is_weekend_pend and seg.upper().startswith(("NSE", "BSE", "MCX", "NFO", "BFO")):
            return True
        if seg.upper().startswith("MCX"):
            if _mcx_holiday_pend:
                return True
        elif seg.upper().startswith(("NSE", "BSE", "NFO", "BFO")) and _nse_holiday_pend:
            return True
        # The super-admin's Market Control window, when switched on, IS the
        # session: users trade NSE index futures until 15:40 if that is what
        # it says. The calendar's fixed 15:30 below used to freeze resting
        # orders for those ten minutes while the market was still open
        # (NIFTY26NOVFUT SELL LIMIT 25549.9, 19 Nov: LTP 25550.2 at 15:37:12,
        # never filled).
        if mc_open is not None:
            return not mc_open
        # Out of session = past close (15:30→midnight) OR before open
        # (midnight→09:15). Without the pre-open half a weekday-morning
        # tick of yesterday's stale LTP would cross a parked LIMIT / SL-M
        # and fire a phantom fill at a price nobody traded at — the
        # "limit order sahi nahi chal raha" symptom. Crypto / forex
        # (24×7 / 24×5) return None from both helpers and stay live.
        return is_after_close(seg, _now_pend) or is_before_open(seg, _now_pend)

    def closed(o: Any) -> bool:
        seg = getattr(o.instrument, "segment", None)
        return _order_segment_closed(str(seg) if seg else None, _mc_pend.get(_mc_row(o)))

    return closed


async def trigger_pending_orders() -> int:
    """One pass over all OPEN/PARTIAL non-MARKET orders. Returns how many
    orders fired this pass. Logs but never raises — a single bad order
    must not stop the others.

    Fill-price contract: when a LIMIT order's trigger is met the trade
    books at the LIMIT price (what the user typed), not at the LTP that
    the poller happened to read at fire time. Same for SL-M: fills at
    the user's TRIGGER price. Previously this path called
    `execute_market_order(o)` with no `expected_price`, so the engine
    picked up bid/ask/LTP and the realised fill drifted away from the
    user's order — e.g. a BUY LIMIT at 79222 used to record at the
    LTP-of-the-moment (which after a fast tick down could be 79215, a
    7-rupee discrepancy the user noticed in the Orders tab). Passing
    `expected_price = limit_or_trigger` makes the engine use that value
    directly. The engine still clamps to ±1% of live bid/ask as an
    anti-tamper guard, but `_should_fill` only allows fires once LTP
    has crossed the user's price, so the limit/trigger is always well
    inside that cap by definition.
    """
    triggered = 0
    try:
        rows = await Order.find(
            {
                "status": {"$in": [OrderStatus.OPEN.value, OrderStatus.PARTIAL.value]},
                "order_type": {"$in": [OrderType.LIMIT.value, OrderType.SL_M.value]},
            }
        ).to_list()
    except Exception:
        logger.exception("pending_order_scan_failed")
        return 0

    if not rows:
        return 0

    # Build LTP snapshot from _state directly (same price the user's chart shows).
    # Previously used get_ltp() which goes through a 700ms cache → on cache miss
    # hits _zerodha_overlay → reads zerodha.ticks_by_token (updated immediately on
    # every WS tick). That diverges from _state (updated every ~1s by market_tick
    # loop): a momentary WS tick that hadn't appeared on the chart yet could still
    # cross a limit and fire the order — user sees price at 102 on chart, order
    # fires because get_ltp() caught a 99.8 tick still invisible to the chart.
    # get_ltp_instant() reads _state directly: O(1) sync, no cache, no REST calls,
    # consistent with what the chart shows.
    # `get_ltp_live` prefers the raw websocket tick over the 1-second `_state`
    # snapshot, so a trigger fires the moment the price crosses instead of
    # waiting for the next tick-loop pass. It respects the market-control
    # freeze, so a closed segment still holds its last price and nothing fires.
    #
    # This can lead the chart by up to a second, which is fine and deliberate:
    # a LIMIT books at the user's OWN limit price (`expected_price` below), not
    # at whatever the poller read, so firing sooner only gets them their price
    # sooner. The old fill-price drift was a separate bug and stays fixed.
    unique_tokens = list({o.instrument.token for o in rows})
    ltp_map: dict[str, Decimal | None] = {
        tok: market_data_service.get_ltp_live(tok) for tok in unique_tokens
    }

    # Day-extreme snapshot (session high / low) for the miss-a-tick fallback in
    # `_should_fill`. Read from the same in-memory `_state` the chart shows via
    # `get_quote_instant` — O(1), no network. A level the tape traded through on
    # a new high/low fires even when no LTP tick the poller read landed on it.
    # 0 / missing means the feed hasn't populated OHLC yet → treat as "unknown"
    # (None) so the fallback simply stays off and the plain LTP check governs.
    day_high_map: dict[str, Decimal | None] = {}
    day_low_map: dict[str, Decimal | None] = {}
    for tok in unique_tokens:
        try:
            q = market_data_service.get_quote_instant(tok)
            hi = to_decimal(q.get("high") or 0)
            lo = to_decimal(q.get("low") or 0)
            day_high_map[tok] = hi if hi > 0 else None
            day_low_map[tok] = lo if lo > 0 else None
        except Exception:
            day_high_map[tok] = None
            day_low_map[tok] = None

    # Cross-worker dedup. The poller runs in every uvicorn worker — without
    # a distributed claim, two workers reading the same OPEN limit order in
    # the same 1.5 s tick both called `execute_market_order` and TWO trades
    # landed in History for the same fire (the user-reported "limit order
    # 2 baar execute hua" bug). Redis SETNX with a 10 s TTL is enough: only
    # the first worker to claim the order_id key proceeds; the rest skip.
    from app.core.redis_client import idempotency_check_and_set

    _segment_closed = await resting_order_closed_gate(rows)

    for o in rows:
        try:
            if _segment_closed(o):
                continue
            # Market open: never fire on the previous session's price or range
            # (see `_price_is_from_today`); wait for today's first tick.
            if not _price_is_from_today(o.instrument.token):
                continue
            ltp = ltp_map.get(o.instrument.token)
            # ltp=0 is as bad as ltp=None — BUY LIMIT would falsely fire
            # because (0 <= any_positive_price) is always True.
            if ltp is None or ltp <= 0:
                continue
            limit_price = to_decimal(o.price)
            trigger_price = to_decimal(o.trigger_price)
            day_high = day_high_map.get(o.instrument.token)
            day_low = day_low_map.get(o.instrument.token)
            _ref_hi = to_decimal(o.range_ref_high) if o.range_ref_high is not None else None
            _ref_lo = to_decimal(o.range_ref_low) if o.range_ref_low is not None else None
            if not _should_fill(o.order_type, o.action, ltp, limit_price,
                                 trigger_price, day_high, day_low,
                                 _ref_hi, _ref_lo):
                continue
            # Lock the fill at the user's specified price. LIMIT books
            # at `o.price`; SL-M books at `o.trigger_price`.
            if o.order_type == OrderType.LIMIT and limit_price > 0:
                fill_at = limit_price
            elif o.order_type == OrderType.SL_M and trigger_price > 0:
                fill_at = trigger_price
            else:
                fill_at = None

            # Execution-time sanity: if the fill price deviates more than 50%
            # from current LTP the price feed is suspect — skip this tick
            # and let the order sit until the feed recovers.
            #
            # EXCEPTION for a day-extreme fire: when the level sits inside
            # today's [low, high] the market demonstrably traded there this
            # session, so the fill is sane even if the LTP has since travelled
            # far away (a big intraday round-trip). Only apply the LTP-deviation
            # reject when the level is OUTSIDE the day range (feed genuinely
            # suspect) — otherwise a legit TP/SL fired off the session extreme
            # would be wrongly skipped.
            within_day_range = (
                day_low is not None and day_high is not None
                and day_low <= fill_at <= day_high
            ) if fill_at is not None else False
            if fill_at is not None and fill_at > 0 and not within_day_range:
                _exec_dev = abs(fill_at - ltp) / ltp * 100
                if _exec_dev > Decimal("50"):
                    logger.warning(
                        "pending_order_fill_price_deviation_too_large",
                        extra={
                            "order_id": str(o.id),
                            "symbol": o.instrument.symbol,
                            "fill_at": str(fill_at),
                            "ltp": str(ltp),
                            "deviation_pct": float(_exec_dev),
                        },
                    )
                    continue

            # Atomic claim. TTL is generously sized vs the expected
            # execute_market_order latency (~50-200 ms) so the key only
            # outlives a real fire long enough to swallow a duplicate from
            # a concurrent worker — never long enough to block a legitimate
            # retry after a crash.
            claim_key = f"pending_fire:{o.id}"
            try:
                claimed = await idempotency_check_and_set(claim_key, ttl_sec=10)
            except Exception:
                logger.exception("pending_fire_claim_failed", extra={"order_id": str(o.id)})
                claimed = False
            if not claimed:
                logger.info(
                    "pending_order_skip_already_claimed",
                    extra={"order_id": str(o.id), "symbol": o.instrument.symbol},
                )
                continue

            logger.info(
                "pending_order_firing",
                extra={
                    "order_id": str(o.id),
                    "symbol": o.instrument.symbol,
                    "action": o.action.value if hasattr(o.action, "value") else str(o.action),
                    "order_type": o.order_type.value if hasattr(o.order_type, "value") else str(o.order_type),
                    "limit_price": str(limit_price),
                    "trigger_price": str(trigger_price),
                    "ltp_at_fire": str(ltp),
                    "fill_at": str(fill_at),
                    "day_high": str(day_high) if day_high is not None else None,
                    "day_low": str(day_low) if day_low is not None else None,
                    # Did the LTP itself cross, or did the day-extreme fallback
                    # catch a level the tape traded through with no LTP tick?
                    "fired_on": "ltp" if _should_fill(
                        o.order_type, o.action, ltp, limit_price, trigger_price
                    ) else "day_extreme",
                },
            )
            # Fyers price check (added at the client's request) — snapshot
            # Zerodha + Fyers the moment this resting order fills, and judge
            # whether Fyers shows the market reaching its level. Report-only:
            # the fill never waits for it. Demo accounts are skipped, as at
            # placement.
            fyers_check = None
            if not bool(getattr(o, "is_demo", False)):
                from app.services import fyers_price_check

                fyers_check = fyers_price_check.start(o.instrument)
            try:
                fill = await execute_market_order(o, cached_ltp=ltp, expected_price=fill_at)
            except Exception:
                if fyers_check is not None:
                    fyers_price_check.cancel(fyers_check)
                raise
            if fyers_check is not None:
                from app.utils.background import fire_and_forget

                fire_and_forget(
                    fyers_price_check.finish(fyers_check, order=o, trade=fill, user=None),
                    label="fyers_price_check_pending",
                )
            triggered += 1
        except Exception:
            logger.exception(
                "pending_order_trigger_failed",
                extra={"order_id": str(o.id), "symbol": o.instrument.symbol},
            )
    return triggered


async def pending_order_poller(interval_sec: float = 0.1) -> None:
    """Background loop launched from the lifespan. Idempotent — second call
    returns immediately.

    100 ms, not the old 1.5 s. The pass is cheap — the scan is indexed and
    measures 0.8 ms on production, and the price check is an in-memory dict
    lookup per token — and the loop is leader-gated, so exactly one worker
    runs it however many are up.
    """
    global _poller_running
    if _poller_running:
        return
    _poller_running = True
    logger.info("pending_order_poller_started", extra={"interval_sec": interval_sec})
    try:
        import asyncio as _asyncio
        while _poller_running:
            n = await trigger_pending_orders()
            if n:
                logger.info("pending_orders_triggered", extra={"count": n})
            await _asyncio.sleep(interval_sec)
    finally:
        _poller_running = False
        logger.info("pending_order_poller_stopped")


def stop_pending_order_poller() -> None:
    global _poller_running
    _poller_running = False
