"""User order endpoints — place, list, modify, cancel."""

from __future__ import annotations

import asyncio
from datetime import datetime

from beanie import PydanticObjectId
from fastapi import APIRouter, HTTPException, Query, Request

from app.core.dependencies import CurrentUser
from app.core.rate_limit import rate_limit
from app.models.audit_log import AuditAction, AuditLog
from app.models.order import Order, OrderStatus, OrderType, order_reason_code
from app.models.position import Position
from app.schemas.common import APIResponse
from app.schemas.trading import ModifyOrderRequest, OrderOut, PlaceOrderRequest
from app.services import audit_service, order_service

router = APIRouter(prefix="/orders", tags=["user-orders"])


def _client_ip(request: Request) -> str:
    """Best-effort client-IP extraction. Honours X-Forwarded-For so nginx /
    CloudFront proxies don't all show up as 127.0.0.1 in the audit log."""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "0.0.0.0"


def _serialize(o: Order, *, pnl_inr: str | None = None) -> dict:
    return {
        "id": str(o.id),
        "order_number": o.order_number,
        "user_id": str(o.user_id),
        "symbol": o.instrument.symbol,
        "exchange": str(o.instrument.exchange),
        "segment": o.instrument.segment,
        # Instrument token — needed by the Orders page to fetch live LTP
        # per symbol so the P&L column works for all executed orders, not
        # just those that still have an open position.
        "token": o.instrument.token,
        "instrument_token": o.instrument.token,
        "action": o.action.value,
        "order_type": o.order_type.value,
        "product_type": o.product_type.value,
        "validity": o.validity.value,
        "lots": o.lots,
        "quantity": o.quantity,
        "filled_quantity": o.filled_quantity,
        "pending_quantity": o.pending_quantity,
        "price": str(o.price),
        "trigger_price": str(o.trigger_price),
        "average_price": str(o.average_price),
        "status": o.status.value,
        "rejection_reason": o.rejection_reason,
        # Why this order happened — SL_HIT / TP_HIT / STOP_OUT / AUTO /
        # ADMIN_CLOSE / ADMIN / USER (shown on the Orders "Reason" column).
        "reason": order_reason_code(o),
        "is_amo": o.is_amo,
        "margin_blocked": str(o.margin_blocked),
        "brokerage": str(o.brokerage),
        "other_charges": str(o.other_charges),
        "bracket_stop_loss": str(o.bracket_stop_loss) if o.bracket_stop_loss is not None else None,
        "bracket_target": str(o.bracket_target) if o.bracket_target is not None else None,
        # Realized P&L in INR, frozen at fill time for closing legs. Used by
        # the History tab so closed-trade P&L stays fixed (instead of
        # floating against live LTP) and is rendered in INR even for
        # USD-quoted instruments (BTCUSD, XAUUSD, …). None for opening
        # fills (they have no realized P&L yet).
        "pnl_inr": pnl_inr,
        "created_at": o.created_at,
        "executed_at": o.executed_at,
        "cancelled_at": getattr(o, "cancelled_at", None),
        "updated_at": getattr(o, "updated_at", None),
    }


async def _pnl_inr_by_order(orders: list[Order]) -> dict[str, str]:
    """Bulk-fetch the `pnl_inr` from each order's associated trade. One
    Mongo round-trip for the whole page instead of N per-order lookups.
    Returns `{order_id_str: pnl_inr_str}` for orders whose trade(s) carry
    a non-null pnl_inr (closing fills only)."""
    from app.models.trade import Trade

    order_ids = [o.id for o in orders if o.id is not None]
    if not order_ids:
        return {}
    trades = await Trade.find({"order_id": {"$in": order_ids}}).to_list()
    out: dict[str, str] = {}
    for t in trades:
        if t.pnl_inr is None:
            continue
        # Sum across multiple fills of the same order (partial closes).
        key = str(t.order_id)
        prev = out.get(key)
        if prev is None:
            out[key] = str(t.pnl_inr)
        else:
            from decimal import Decimal as _D

            out[key] = str(_D(prev) + _D(str(t.pnl_inr)))
    return out


@router.get("", response_model=APIResponse[list[OrderOut]])
async def list_orders(
    user: CurrentUser,
    status: str | None = None,
    limit: int = Query(default=100, le=500),
    skip: int = 0,
):
    rows = await order_service.list_for_user(user.id, status=status, limit=limit, skip=skip)
    pnl_map = await _pnl_inr_by_order(rows)
    return APIResponse(data=[_serialize(o, pnl_inr=pnl_map.get(str(o.id))) for o in rows])


# Changes shown in the Order history next to the orders themselves (client,
# 7 Dec 2026: "modified, edited, deleted orders etc."). A cancel is not here:
# the cancelled order is already its own row (marked when an admin did it).
_HISTORY_EVENTS: dict[AuditAction, str] = {
    AuditAction.ORDER_MODIFY: "MODIFIED",  # or APPROVED, see _history_event
    AuditAction.SL_TP_UPDATE: "SL_TP",
    AuditAction.POSITION_EDIT: "EDITED",
    AuditAction.POSITION_REOPEN: "REOPENED",
    AuditAction.POSITION_DELETE: "DELETED",
}
_WORKING_STATUSES = [OrderStatus.PENDING.value, OrderStatus.OPEN.value]


def _diff(old: dict | None, new: dict | None) -> list[dict]:
    old, new = old or {}, new or {}
    return [
        {"field": k, "old": old.get(k), "new": new.get(k)}
        for k in new
        if str(old.get(k)) != str(new.get(k))
    ]


def _history_event(ev: AuditLog, user_id: PydanticObjectId, orders: dict, positions: dict) -> dict:
    meta = ev.metadata or {}
    kind = _HISTORY_EVENTS[ev.action]
    changes = _diff(ev.old_values, ev.new_values)
    row: dict = {
        "symbol": meta.get("symbol"),
        "exchange": meta.get("exchange"),
        "segment": meta.get("segment"),
        "action": None,
        "order_type": None,
        "lots": None,
        "order_number": meta.get("order_number"),
    }
    if ev.entity_type == "Order":
        o = orders.get(ev.entity_id)
        if o is not None:
            row.update(
                symbol=o.instrument.symbol,
                exchange=str(o.instrument.exchange),
                segment=o.instrument.segment,
                action=o.action.value,
                order_type=o.order_type.value,
                lots=o.lots,
                order_number=o.order_number,
            )
        if (ev.new_values or {}).get("approved"):
            kind = "APPROVED"
            changes = [{"field": "fill_price", "old": None, "new": ev.new_values.get("fill_price")}]
    else:
        # Lots stay blank for a position change: a position's lots go through
        # the positions API's legacy lot-size resolution, which this feed
        # doesn't repeat. A delete names the size it removed instead.
        p = positions.get(ev.entity_id)
        side = meta.get("opened_side")
        if p is not None:
            row.update(
                symbol=p.instrument.symbol,
                exchange=str(p.instrument.exchange),
                segment=p.instrument.segment,
            )
            side = side or str(getattr(p, "opened_side", None) or "")
        side = str(side or "").upper()
        row["action"] = side if side in ("BUY", "SELL") else None
        if ev.action == AuditAction.POSITION_REOPEN:
            changes = [
                {"field": "realized_pnl_reversed", "old": None, "new": meta.get("reversed_realized_pnl")},
            ]
        elif ev.action == AuditAction.POSITION_DELETE:
            changes = [
                {"field": "quantity", "old": None, "new": meta.get("opening_quantity")},
                {"field": "realized_pnl_reversed", "old": None, "new": meta.get("realized_pnl_reversed_inr")},
            ]
    return {
        "kind": "event",
        "id": f"ev_{ev.id}",
        "event": kind,
        "by": "YOU" if ev.user_id == user_id else "ADMIN",
        "changes": changes,
        "at": ev.created_at,
        "created_at": ev.created_at,
        **row,
    }


@router.get("/history", response_model=APIResponse[dict])
async def order_history(
    user: CurrentUser,
    before: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=200),
):
    """Order history feed, newest first: every order that is no longer
    working (Executed / Cancelled / Rejected …) plus the changes made along the
    way — a pending order modified, an SL / target moved, and a position the
    admin edited, reopened or deleted. Page with `before` = the previous
    page's `next_before`."""
    oq: dict = {"user_id": user.id, "status": {"$nin": _WORKING_STATUSES}}
    eq: dict = {"target_user_id": user.id, "action": {"$in": [a.value for a in _HISTORY_EVENTS]}}
    if before is not None:
        oq["created_at"] = {"$lt": before}
        eq["created_at"] = {"$lt": before}
    orders, events = await asyncio.gather(
        Order.find(oq).sort("-created_at").limit(limit).to_list(),
        AuditLog.find(eq).sort("-created_at").limit(limit).to_list(),
    )

    # Who cancelled: an admin cancel is the only cancel the user didn't do.
    order_ids = [str(o.id) for o in orders if o.status == OrderStatus.CANCELLED]
    admin_cancelled: set[str] = set()
    if order_ids:
        rows = await AuditLog.find(
            {
                "action": AuditAction.ORDER_CANCEL.value,
                "entity_type": "Order",
                "entity_id": {"$in": order_ids},
                "user_id": {"$ne": user.id},
            }
        ).to_list()
        admin_cancelled = {r.entity_id for r in rows if r.entity_id}

    # The orders / positions the events point at, one query each.
    ev_order_ids = {e.entity_id for e in events if e.entity_type == "Order" and e.entity_id}
    ev_pos_ids = {e.entity_id for e in events if e.entity_type == "Position" and e.entity_id}

    async def _load(model, ids: set[str]) -> dict:
        oids = [PydanticObjectId(i) for i in ids if PydanticObjectId.is_valid(i)]
        if not oids:
            return {}
        docs = await model.find({"_id": {"$in": oids}, "user_id": user.id}).to_list()
        return {str(d.id): d for d in docs}

    ev_orders, ev_positions, pnl_map = await asyncio.gather(
        _load(Order, ev_order_ids), _load(Position, ev_pos_ids), _pnl_inr_by_order(orders)
    )

    items: list[dict] = []
    for o in orders:
        row = _serialize(o, pnl_inr=pnl_map.get(str(o.id)))
        row.update(
            kind="order",
            at=o.created_at,
            cancelled_by="ADMIN" if str(o.id) in admin_cancelled else None,
        )
        items.append(row)
    items += [_history_event(e, user.id, ev_orders, ev_positions) for e in events]
    items.sort(key=lambda r: r["at"], reverse=True)
    items = items[:limit]
    next_before = items[-1]["at"] if len(items) == limit else None
    return APIResponse(data={"items": items, "next_before": next_before})


@router.post("", response_model=APIResponse[OrderOut], dependencies=[rate_limit("trading")])
async def place(payload: PlaceOrderRequest, user: CurrentUser, request: Request):
    # Convert unexpected exceptions into a structured 400 with the actual
    # cause attached so the mobile/web client doesn't just see a generic
    # "An unexpected error occurred" 500. Known app errors (NotFoundError,
    # ValidationFailedError, etc.) bubble up untouched — they already
    # carry user-friendly messages.
    import logging
    from app.core.exceptions import AppError

    log = logging.getLogger(__name__)
    try:
        o = await order_service.place_order(user=user, payload=payload.model_dump())
    except AppError:
        # AppError subclasses are handled by the app-level handler with
        # specific codes/messages — let them through.
        raise
    except HTTPException:
        raise
    except Exception as e:
        log.exception(
            "place_order_failed user=%s token=%s action=%s lots=%s",
            user.id,
            payload.model_dump().get("token"),
            payload.model_dump().get("action"),
            payload.model_dump().get("lots"),
        )
        # 400 + ORDER_FAILED so the client surfaces the real reason instead
        # of "An unexpected error occurred".
        raise HTTPException(
            status_code=400,
            detail=f"Order failed: {type(e).__name__}: {str(e)[:200]}",
        ) from e
    # Audit the placement so the admin Activity view shows what the user
    # actually did — captures IP + user-agent so reviewers can spot
    # multi-device / cross-IP activity on one account. FIRE-AND-FORGET:
    # the audit row is write-once history, irrelevant to the response, so
    # it must not add a DB round-trip to the trader's place-order latency.
    # Wrapped so an audit-scheduling hiccup can NEVER fail the placement
    # the user already committed (the order is placed at this point).
    try:
        from app.utils.background import fire_and_forget

        fire_and_forget(
            audit_service.log_event(
                action=AuditAction.ORDER_PLACE,
                entity_type="Order",
                entity_id=o.id,
                actor_id=user.id,
                target_user_id=user.id,
                ip_address=_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                metadata={
                    "symbol": o.instrument.symbol,
                    "action": o.action.value,
                    "order_type": o.order_type.value,
                    "product_type": o.product_type.value,
                    "quantity": o.quantity,
                    "price": str(o.price),
                },
            ),
            label="order_place_audit",
        )
    except Exception:
        logger.exception("order_place_audit_schedule_failed")
    return APIResponse(data=_serialize(o))


@router.get("/{order_id}", response_model=APIResponse[OrderOut])
async def detail(order_id: str, user: CurrentUser):
    o = await Order.get(PydanticObjectId(order_id))
    if o is None or o.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    return APIResponse(data=_serialize(o))


@router.delete("/{order_id}", response_model=APIResponse[OrderOut])
async def cancel(order_id: str, user: CurrentUser, request: Request):
    o = await order_service.cancel(user.id, order_id)
    await audit_service.log_event(
        action=AuditAction.ORDER_CANCEL,
        entity_type="Order",
        entity_id=o.id,
        actor_id=user.id,
        target_user_id=user.id,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        metadata={
            "symbol": o.instrument.symbol,
            "order_number": o.order_number,
        },
    )
    return APIResponse(data=_serialize(o))


@router.put("/{order_id}", response_model=APIResponse[OrderOut])
async def modify(order_id: str, payload: ModifyOrderRequest, user: CurrentUser, request: Request):
    o = await Order.get(PydanticObjectId(order_id))
    if o is None or o.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    if o.status not in (OrderStatus.OPEN, OrderStatus.PENDING):
        raise HTTPException(status_code=400, detail="Cannot modify a non-open order")
    old_values = _modify_snapshot(o)
    if payload.lots is not None:
        o.lots = payload.lots
        o.quantity = payload.lots * max(1, o.instrument.lot_size or 1)
        o.pending_quantity = max(0, o.quantity - o.filled_quantity)
    level_moved = payload.price is not None or payload.trigger_price is not None
    if payload.price is not None:
        from bson import Decimal128
        o.price = Decimal128(str(payload.price))
    if payload.trigger_price is not None:
        from bson import Decimal128
        o.trigger_price = Decimal128(str(payload.trigger_price))
    if level_moved:
        # A modify may not hand the user an instant fill. Today's high-low band
        # straddles the live price, so "somewhere between high and low" is a
        # BUY level above the market (or a SELL below it) half the time, and
        # the poller fills that on its very next pass — at a price the user
        # was trying to WAIT for. Operator: "high low ke beech me order modify
        # hoke bhi mat lage." Placing a market order is how you take the
        # market; editing a resting order is not.
        from app.services import market_data_service, matching_engine
        from app.utils.decimal_utils import to_decimal

        _q = await market_data_service.get_quote(o.instrument.token)
        _ltp = to_decimal(_q.get("ltp") or 0)
        # No live price (feed down, session closed) → nothing to judge against,
        # and the poller cannot fire it either. Let the edit through.
        _level = to_decimal(
            (o.trigger_price if o.order_type == OrderType.SL_M else o.price) or 0
        )
        if _ltp > 0 and matching_engine.would_fill_now(
            o.order_type, o.action, _ltp, to_decimal(o.price or 0),
            to_decimal(o.trigger_price or 0),
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{o.action.value} {o.order_type.value} at {_level} is already "
                    f"through the live price {_ltp} — it would fill the moment it is "
                    f"saved. Move it to the side of the market you are waiting on, "
                    f"or place a MARKET order to trade now."
                ),
            )

        # And no edit INTO the day's range at all — operator's rule, stricter
        # than the fill check above and on purpose. A level the session has
        # already traded through is one the tape can revisit at any moment;
        # they want an edited order pointed somewhere the day has NOT been, so
        # it waits for a genuinely new price instead of sitting inside the
        # band. Operator: "high and low ke beech ka na lage edit karke bhi —
        # pop de ki edit nahi hoga."
        _day_high = to_decimal(_q.get("high") or 0)
        _day_low = to_decimal(_q.get("low") or 0)
        if _day_high > 0 and _day_low > 0 and _day_low <= _level <= _day_high:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{_level} is inside today's range ({_day_low} – {_day_high}), "
                    f"which the market has already traded through. A resting order "
                    f"has to point outside it: BUY below {_day_low}, or SELL above "
                    f"{_day_high}."
                ),
            )
        # A new level needs a new watermark, or the day-extreme fallback reads
        # the mark taken when the order was first parked and fires a level that
        # sits inside today's range the moment it is saved.
        await order_service.restamp_range_ref(o)
    await o.save()
    # The order is overwritten in place, so this audit row is the only record
    # of what it was before — the Order history tab lists it as "Modified".
    new_values = _modify_snapshot(o)
    if new_values != old_values:
        await audit_service.log_event(
            action=AuditAction.ORDER_MODIFY,
            entity_type="Order",
            entity_id=o.id,
            actor_id=user.id,
            target_user_id=user.id,
            old_values=old_values,
            new_values=new_values,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            metadata={
                "symbol": o.instrument.symbol,
                "order_number": o.order_number,
            },
        )
    return APIResponse(data=_serialize(o))


def _modify_snapshot(o: Order) -> dict:
    """The fields a user modify can change, as strings for the audit row."""
    return {
        "lots": o.lots,
        "price": str(o.price),
        "trigger_price": str(o.trigger_price),
    }
