"""Watchlist CRUD."""

from __future__ import annotations

import logging

from beanie import PydanticObjectId
from fastapi import APIRouter, HTTPException

from app.core.dependencies import CurrentUser
from app.core.redis_client import publish
from app.models._base import Exchange
from app.models.watchlist import Watchlist, WatchlistItem
from app.schemas.common import APIResponse
from app.schemas.trading import WatchlistAddItem, WatchlistCreate
from app.services import instrument_service, market_data_service

logger = logging.getLogger(__name__)


async def _contract_fields(tokens: list[str]) -> dict[str, dict]:
    """Expiry / strike for watchlist rows, so the panel can print the contract
    date under the symbol ("04 Dec") — client asked for it like the reference
    app's MCX Futures tiles. One query per list, not per row — the quotes
    endpoint polls every 2 s.

    Option rows stored without strike / expiry (mirrored from a bare on-demand
    subscription) are filled from the Zerodha catalog, same as search —
    read-only, nothing is written back. Equity / forex / crypto rows come back
    with expiry None and render the symbol alone.
    """
    from app.models.instrument import Instrument

    if not tokens:
        return {}
    insts = await Instrument.find({"token": {"$in": list(set(tokens))}}).to_list()

    def _it(i) -> str:
        v = i.instrument_type
        return (v.value if hasattr(v, "value") else str(v or "")).upper()

    try:
        fix = await instrument_service.catalog_option_fields(
            [i for i in insts if _it(i) in ("CE", "PE") and (i.strike is None or i.expiry is None)]
        )
    except Exception:  # noqa: BLE001 — a cold catalog must never break the watchlist
        fix = {}

    out: dict[str, dict] = {}
    for i in insts:
        f = fix.get(i.token) or {}
        expiry = i.expiry or f.get("expiry")
        strike = i.strike if i.strike is not None else f.get("strike")
        out[i.token] = {
            "expiry": str(expiry)[:10] if expiry else None,
            "strike": str(strike) if strike else None,
        }
    return out


async def _notify_marketwatch_changed(
    user_id: PydanticObjectId, action: str, payload: dict | None = None,
) -> None:
    """Fan a `marketwatch` event to every open WS session of this user so
    the other client (apk / web / mobile-web) invalidates its watchlist
    cache instantly — no waiting for the next REST poll. Best-effort: a
    Redis hiccup never rolls back the DB write that just succeeded.
    """
    try:
        await publish(
            f"user:{user_id}:marketwatch",
            {"type": "marketwatch", "payload": {"action": action, **(payload or {})}},
        )
    except Exception:  # noqa: BLE001 — best-effort
        logger.warning("watchlist_publish_failed", extra={"user_id": str(user_id)})


async def _zerodha_subscribe(token: str, symbol: str, exchange: str) -> None:
    """Best-effort: subscribe one instrument to the live Zerodha ticker. Only
    runs for numeric Kite tokens (Indian segments); skips Infoway-mirrored
    forex/crypto/metal tokens which are handled separately."""
    try:
        token_int = int(token)
    except (TypeError, ValueError):
        return  # Infoway / synthetic token — Zerodha doesn't know it
    try:
        from app.services.zerodha_service import zerodha
        await zerodha.subscribe_tokens_on_demand(
            [token_int],
            symbols={token_int: {"symbol": symbol, "exchange": exchange}},
        )
    except Exception:
        logger.warning("watchlist_zerodha_subscribe_failed", extra={"token": token})


async def _zerodha_unsubscribe_if_orphan(token: str) -> None:
    """Unsubscribe from Zerodha only if NO user has this instrument in any
    watchlist anymore — saves WS slots without breaking other traders."""
    try:
        token_int = int(token)
    except (TypeError, ValueError):
        return
    still_used = await WatchlistItem.find_one(WatchlistItem.instrument_token == token)
    if still_used is not None:
        return  # someone else still wants ticks for this instrument
    try:
        from app.services.zerodha_service import zerodha
        await zerodha.unsubscribe_tokens_on_demand([token_int])
    except Exception:
        logger.warning("watchlist_zerodha_unsubscribe_failed", extra={"token": token})

router = APIRouter(prefix="/marketwatch", tags=["user-marketwatch"])


@router.get("/special-sessions", response_model=APIResponse[dict])
async def special_sessions(user: CurrentUser):
    """Today's special sessions (Muhurat) per exchange, so the app's own
    "market is closed" pre-check opens the buttons exactly when the server
    will accept the order: {"NSE": {"open": "18:00", "close": "19:00"}}."""
    from app.services import holiday_service

    out = {}
    for ex in ("NSE", "MCX"):
        ss = await holiday_service.special_session(ex)
        if ss is not None:
            out[ex] = {"open": f"{ss[0]:%H:%M}", "close": f"{ss[1]:%H:%M}"}
    return APIResponse(data=out)

MAX_WATCHLISTS = 10


# ── Per-segment managed instrument lists ──────────────────────────────
# Indian-segment chips (NSE EQ / NSE FUT / NSE OPT / BSE * / MCX *) are
# user-managed: instead of showing every Kite-cached instrument under the
# chip, the panel only shows what THIS user has explicitly added. We reuse
# the Watchlist model with a reserved name convention ``__seg_<NAME>`` so
# the regular favourites watchlist list isn't polluted with system rows.
_SEG_WL_PREFIX = "__seg_"

# Whitelist of admin-row names that can have a managed list. Keeps a user
# from creating an arbitrary watchlist under any string.
_ALLOWED_SEG_NAMES = frozenset(
    {
        "NSE_EQ", "NSE_FUT", "NSE_OPT",
        "BSE_EQ", "BSE_FUT", "BSE_OPT",
        "MCX_FUT", "MCX_OPT",
    }
)


async def _get_or_create_segment_watchlist(
    user_id: PydanticObjectId, segment_name: str
) -> Watchlist:
    """Auto-create the system watchlist for this user×segment. Idempotent."""
    name = _SEG_WL_PREFIX + segment_name
    wl = await Watchlist.find_one(
        Watchlist.user_id == user_id, Watchlist.name == name
    )
    if wl is not None:
        return wl
    wl = Watchlist(user_id=user_id, name=name, sort_order=999, is_default=False)
    await wl.insert()
    return wl


@router.get("/segment/{segment_name}/items", response_model=APIResponse[list])
async def list_segment_items(segment_name: str, user: CurrentUser):
    """Return only the instruments THIS user has explicitly added under
    the given Indian-segment chip (NSE_EQ, MCX_OPT, etc.). Empty list on
    first access — the user adds items via the search-and-add flow.

    Block-aware: when the admin has paused the segment, returns an empty
    list so the favourite tile renders empty + the chip itself is hidden
    by the InstrumentsPanel filter. Also auto-hides any stored items
    whose instrument's CURRENT segment is in the inactive set (covers
    cross-segment items added under a different bucket).
    """
    seg = segment_name.upper()
    if seg not in _ALLOWED_SEG_NAMES:
        raise HTTPException(status_code=400, detail=f"Unsupported segment: {segment_name}")

    # If the bucket itself is paused, return nothing — same effect as
    # the search filter hiding the chip. User-scoped so sub-admin pool
    # blocks reach their members.
    from app.services.netting_service import inactive_admin_rows, inactive_instrument_segments

    inactive_admin = await inactive_admin_rows(user_id=user.id)
    if seg in inactive_admin:
        return APIResponse(data=[])

    inactive_segs = await inactive_instrument_segments(user_id=user.id)

    wl = await _get_or_create_segment_watchlist(user.id, seg)
    items = (
        await WatchlistItem.find(WatchlistItem.watchlist_id == wl.id)
        .sort("sort_order")
        .to_list()
    )

    # Cross-segment hide: if any stored item points at an instrument
    # whose segment is now inactive, drop it from the response so the
    # tile cleans itself up on the next poll. Auditing the DB row is
    # left to a periodic background sweep; this filter is the user-
    # facing zero-cost path.
    if inactive_segs:
        from app.models.instrument import Instrument

        tokens = [it.instrument_token for it in items]
        token_segs: dict[str, str] = {}
        if tokens:
            insts = await Instrument.find({"token": {"$in": tokens}}).to_list()
            for inst in insts:
                token_segs[inst.token] = str(inst.segment)
        items = [
            it
            for it in items
            if token_segs.get(it.instrument_token, "") not in inactive_segs
        ]

    contract = await _contract_fields([it.instrument_token for it in items])
    return APIResponse(
        data=[
            {
                "id": str(it.id),
                "instrument_token": it.instrument_token,
                "symbol": it.symbol,
                "exchange": str(it.exchange),
                **contract.get(it.instrument_token, {}),
            }
            for it in items
        ]
    )


@router.post("/segment/{segment_name}/items", response_model=APIResponse[dict])
async def add_segment_item(
    segment_name: str, payload: WatchlistAddItem, user: CurrentUser
):
    seg = segment_name.upper()
    if seg not in _ALLOWED_SEG_NAMES:
        raise HTTPException(status_code=400, detail=f"Unsupported segment: {segment_name}")
    wl = await _get_or_create_segment_watchlist(user.id, seg)
    inst = await instrument_service.get_by_token(payload.token)
    existing = await WatchlistItem.find_one(
        WatchlistItem.watchlist_id == wl.id,
        WatchlistItem.instrument_token == inst.token,
    )
    if existing is not None:
        return APIResponse(data={"id": str(existing.id), "duplicate": True})
    count = await WatchlistItem.find(WatchlistItem.watchlist_id == wl.id).count()
    item = WatchlistItem(
        watchlist_id=wl.id,
        instrument_token=inst.token,
        symbol=inst.symbol,
        exchange=Exchange(inst.exchange),
        sort_order=count,
    )
    await item.insert()
    await _zerodha_subscribe(inst.token, inst.symbol, str(inst.exchange))
    await _notify_marketwatch_changed(
        user.id, "segment_add", {"segment": seg, "token": inst.token},
    )
    return APIResponse(data={"id": str(item.id)})


@router.delete(
    "/segment/{segment_name}/items/{token}", response_model=APIResponse[dict]
)
async def remove_segment_item(segment_name: str, token: str, user: CurrentUser):
    seg = segment_name.upper()
    if seg not in _ALLOWED_SEG_NAMES:
        raise HTTPException(status_code=400, detail=f"Unsupported segment: {segment_name}")
    wl = await _get_or_create_segment_watchlist(user.id, seg)
    item = await WatchlistItem.find_one(
        WatchlistItem.watchlist_id == wl.id,
        WatchlistItem.instrument_token == token,
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    await item.delete()
    await _zerodha_unsubscribe_if_orphan(token)
    await _notify_marketwatch_changed(
        user.id, "segment_remove", {"segment": seg, "token": token},
    )
    return APIResponse(data={"ok": True})


@router.get("", response_model=APIResponse[list])
async def list_watchlists(user: CurrentUser):
    # Filter out system segment watchlists — they're served by the
    # /segment/* endpoints above and shouldn't pollute the regular
    # favourites list rendering.
    wls = (
        await Watchlist.find(
            Watchlist.user_id == user.id,
            {"name": {"$not": {"$regex": f"^{_SEG_WL_PREFIX}"}}},
        )
        .sort("sort_order", "name")
        .to_list()
    )
    if not wls:
        wl = Watchlist(user_id=user.id, name="My Watchlist", sort_order=0, is_default=True)
        await wl.insert()
        wls = [wl]
    out = []
    for wl in wls:
        items = await WatchlistItem.find(WatchlistItem.watchlist_id == wl.id).sort("sort_order").to_list()
        out.append(
            {
                "id": str(wl.id),
                "name": wl.name,
                "sort_order": wl.sort_order,
                "is_default": wl.is_default,
                "items": [
                    {
                        "id": str(it.id),
                        "instrument_token": it.instrument_token,
                        "symbol": it.symbol,
                        "exchange": str(it.exchange),
                    }
                    for it in items
                ],
            }
        )
    return APIResponse(data=out)


@router.post("", response_model=APIResponse[dict])
async def create(payload: WatchlistCreate, user: CurrentUser):
    count = await Watchlist.find(Watchlist.user_id == user.id).count()
    if count >= MAX_WATCHLISTS:
        raise HTTPException(status_code=400, detail=f"Limit of {MAX_WATCHLISTS} watchlists reached")
    wl = Watchlist(user_id=user.id, name=payload.name.strip(), sort_order=count)
    await wl.insert()
    return APIResponse(data={"id": str(wl.id), "name": wl.name})


@router.delete("/{watchlist_id}", response_model=APIResponse[dict])
async def delete(watchlist_id: str, user: CurrentUser):
    wl = await Watchlist.get(PydanticObjectId(watchlist_id))
    if wl is None or wl.user_id != user.id:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    items = await WatchlistItem.find(WatchlistItem.watchlist_id == wl.id).to_list()
    tokens = [it.instrument_token for it in items]
    await WatchlistItem.find(WatchlistItem.watchlist_id == wl.id).delete()
    await wl.delete()
    # Try to free WS slots for every removed instrument that nobody else holds.
    for tok in tokens:
        await _zerodha_unsubscribe_if_orphan(tok)
    return APIResponse(data={"ok": True})


@router.post("/{watchlist_id}/items", response_model=APIResponse[dict])
async def add_item(watchlist_id: str, payload: WatchlistAddItem, user: CurrentUser):
    wl = await Watchlist.get(PydanticObjectId(watchlist_id))
    if wl is None or wl.user_id != user.id:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    inst = await instrument_service.get_by_token(payload.token)
    existing = await WatchlistItem.find_one(
        WatchlistItem.watchlist_id == wl.id, WatchlistItem.instrument_token == inst.token
    )
    if existing is not None:
        return APIResponse(data={"id": str(existing.id), "duplicate": True})
    count = await WatchlistItem.find(WatchlistItem.watchlist_id == wl.id).count()
    item = WatchlistItem(
        watchlist_id=wl.id,
        instrument_token=inst.token,
        symbol=inst.symbol,
        exchange=Exchange(inst.exchange),
        sort_order=count,
    )
    await item.insert()
    # On-demand Zerodha subscribe — fire ticks for this instrument now that
    # someone wants them. No-op for Infoway-quoted symbols.
    await _zerodha_subscribe(inst.token, inst.symbol, str(inst.exchange))
    await _notify_marketwatch_changed(
        user.id, "add", {"watchlist_id": str(wl.id), "token": inst.token},
    )
    return APIResponse(data={"id": str(item.id)})


@router.delete("/{watchlist_id}/items/{item_id}", response_model=APIResponse[dict])
async def remove_item(watchlist_id: str, item_id: str, user: CurrentUser):
    wl = await Watchlist.get(PydanticObjectId(watchlist_id))
    if wl is None or wl.user_id != user.id:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    # `item_id` is normally the WatchlistItem ObjectId, but some clients send
    # the instrument token instead (e.g. "13145346"). Wrapping a non-ObjectId
    # in PydanticObjectId() used to raise bson.InvalidId → unhandled 500. Parse
    # as ObjectId only when valid, otherwise (or if that misses) fall back to a
    # (watchlist, token) lookup so a bad path param returns a clean 404.
    item = None
    if PydanticObjectId.is_valid(item_id):
        item = await WatchlistItem.get(PydanticObjectId(item_id))
    if item is None:
        item = await WatchlistItem.find_one(
            WatchlistItem.watchlist_id == wl.id,
            WatchlistItem.instrument_token == item_id,
        )
    if item is None or item.watchlist_id != wl.id:
        raise HTTPException(status_code=404, detail="Item not found")
    token = item.instrument_token
    await item.delete()
    # If no other user still has this instrument in any watchlist, free up
    # the Zerodha WS slot.
    await _zerodha_unsubscribe_if_orphan(token)
    await _notify_marketwatch_changed(
        user.id, "remove", {"watchlist_id": str(wl.id), "token": token},
    )
    return APIResponse(data={"ok": True})


@router.get("/{watchlist_id}/quotes", response_model=APIResponse[list])
async def quotes(watchlist_id: str, user: CurrentUser):
    wl = await Watchlist.get(PydanticObjectId(watchlist_id))
    if wl is None or wl.user_id != user.id:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    items = await WatchlistItem.find(WatchlistItem.watchlist_id == wl.id).to_list()

    # Per-symbol block — hide watchlist rows whose symbol has been
    # disabled for this user by an admin / broker / user-level
    # override. Matches the same filter applied on search + option
    # chain so a blocked symbol disappears from EVERY browse surface,
    # not just one.
    from app.services.netting_service import (
        get_user_blocked_symbols,
        is_symbol_blocked_for,
    )

    blocked = await get_user_blocked_symbols(user.id)
    items = [it for it in items if not is_symbol_blocked_for(it.symbol or "", blocked)]

    quotes = await market_data_service.get_display_quotes([it.instrument_token for it in items])
    contract = await _contract_fields([it.instrument_token for it in items])
    return APIResponse(
        data=[
            {
                "instrument_token": it.instrument_token,
                "symbol": it.symbol,
                "exchange": str(it.exchange),
                **contract.get(it.instrument_token, {}),
                **q,
            }
            for it, q in zip(items, quotes)
        ]
    )
