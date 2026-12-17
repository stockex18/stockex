"""Position + Holding maintenance.

Called by the matching engine on each fill: updates the user's open Position
(or closes one out), maintains the per-(user,segment,instrument) tracker,
and for CNC trades writes/updates the long-term Holding record.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from beanie import PydanticObjectId
from bson import Decimal128

from app.models._base import OrderAction, ProductType
from app.models.holding import Holding
from app.models.order import InstrumentRef
from app.models.position import Position, PositionStatus, UserPositionTracker
from app.utils.decimal_utils import (
    ZERO,
    add,
    clean_qty,
    quantize_money,
    sub,
    to_decimal,
    to_decimal128,
)
from app.utils.time_utils import now_utc


async def apply_fill(
    *,
    user_id: PydanticObjectId,
    instrument: InstrumentRef,
    segment_type: str,
    action: OrderAction,
    product_type: ProductType,
    quantity: float,
    price: Decimal,
    margin_used: Decimal,
    stop_loss: Decimal | None = None,
    target: Decimal | None = None,
    is_demo: bool = False,
    margin_pledge: Decimal | None = None,
    is_pledge: bool = False,
) -> Position:
    """Idempotent-ish: looks up an open position for this instrument+product
    and merges. For opposite-side fills it reduces and may close out.

    `margin_pledge` / `is_pledge`: delivery pledge (pledge_service). The pledge
    part of the margin scales with quantity exactly like `margin_used` does."""
    margin_pledge = to_decimal(margin_pledge or 0)
    pos = await Position.find_one(
        Position.user_id == user_id,
        Position.instrument.token == instrument.token,  # type: ignore[union-attr]
        Position.product_type == product_type,
        Position.status == PositionStatus.OPEN,
    )

    signed_qty = quantity if action == OrderAction.BUY else -quantity

    # Capture the prevailing USD/INR rate at the moment of fill — used later
    # to convert P&L on USD-quoted instruments (BTCUSD, EURUSD, …) into INR.
    # ``None`` for instruments already priced in INR.
    from app.services.market_data_service import get_usd_inr_rate, is_usd_quoted_segment

    open_fx_rate = (
        Decimal128(str(round(get_usd_inr_rate(), 4)))
        if is_usd_quoted_segment(segment_type) or is_usd_quoted_segment(instrument.segment)
        else None
    )

    if pos is None:
        pos = Position(
            user_id=user_id,
            instrument=instrument,
            segment_type=segment_type,
            product_type=product_type,
            quantity=signed_qty,
            # Stamp the side at open so the Closed-tab card knows whether
            # the user originally went long or short, even after quantity
            # is reduced to 0 by the closing leg.
            opened_side=action,
            opening_quantity=abs(signed_qty),
            avg_price=Decimal128(str(price)),
            ltp=Decimal128(str(price)),
            margin_used=Decimal128(str(margin_used)),
            is_pledge=is_pledge,
            pledge_margin=Decimal128(str(quantize_money(margin_pledge))),
            stop_loss=Decimal128(str(stop_loss)) if stop_loss is not None else None,
            target=Decimal128(str(target)) if target is not None else None,
            open_usd_inr_rate=open_fx_rate,
            opened_at=now_utc(),
            status=PositionStatus.OPEN,
            is_demo=is_demo,
        )
        await pos.insert()
    else:
        cur_qty = pos.quantity
        new_qty = cur_qty + signed_qty
        cur_avg = to_decimal(pos.avg_price)

        # The position's `margin_used` represents how much wallet margin is
        # currently locked against this position. It must scale with
        # |quantity|, NOT just accumulate on every fill — otherwise SELL
        # legs that close a long add margin on top of the BUY margin instead
        # of releasing it, and the field grows by ~2× per round-trip cycle.
        # We compute the new margin_used below based on what kind of fill
        # this is, then assign it in one place.
        new_margin_used: Decimal | None = None
        # Pledge-backed part of the margin — follows new_margin_used case for case.
        cur_pledge = to_decimal(getattr(pos, "pledge_margin", None) or 0)
        new_pledge: Decimal | None = None

        # Whether the new order's bracket SL/TP should overwrite what's on
        # the position. Only the SAME-direction paths (fresh re-open after
        # close, same-side pyramid, or the new-direction half of a flip)
        # carry SL/TP that make sense for the surviving position. A
        # closing leg's bracket is for THAT closing trade — applying it
        # to the (still-open) original-direction position puts the SL/TP
        # on the wrong side of avg_price, which the risk-enforcer's
        # self-heal then clears the next tick. That's the
        # "SL/TP set kiya par position se gayab ho gaya" symptom.
        apply_brackets = False
        if cur_qty == 0:
            # Previously closed position being reopened on this fill.
            pos.avg_price = Decimal128(str(price))
            pos.quantity = signed_qty
            # Reopen — reset the recorded opening side to the new direction.
            pos.opened_side = action
            pos.opening_quantity = abs(signed_qty)
            new_margin_used = to_decimal(margin_used)
            new_pledge = margin_pledge
            apply_brackets = True
        elif (cur_qty > 0 and signed_qty > 0) or (cur_qty < 0 and signed_qty < 0):
            # Same side (pyramiding): weighted avg, ADD the new leg's margin.
            total = to_decimal(abs(cur_qty) + abs(signed_qty))
            pos.avg_price = Decimal128(
                str(quantize_money((cur_avg * to_decimal(abs(cur_qty)) + price * to_decimal(abs(signed_qty))) / total))
            )
            pos.quantity = new_qty
            pos.opening_quantity = max(float(pos.opening_quantity or 0), abs(new_qty))
            new_margin_used = to_decimal(pos.margin_used) + to_decimal(margin_used)
            new_pledge = cur_pledge + margin_pledge
            apply_brackets = True
        else:
            # Opposite side: realize PnL on the closed portion + release
            # margin proportional to how much of the original was closed.
            closed_qty = min(abs(cur_qty), abs(signed_qty))
            sign = 1 if cur_qty > 0 else -1
            realized = (price - cur_avg) * to_decimal(closed_qty) * sign
            pos.realized_pnl = Decimal128(str(quantize_money(to_decimal(pos.realized_pnl) + realized)))
            pos.quantity = new_qty
            if new_qty == 0:
                # Fully closed: all locked margin against this position is freed.
                pos.status = PositionStatus.CLOSED
                pos.closed_at = now_utc()
                if pos.open_usd_inr_rate is not None and pos.close_usd_inr_rate is None:
                    pos.close_usd_inr_rate = Decimal128(str(round(get_usd_inr_rate(), 4)))
                new_margin_used = to_decimal(0)
                new_pledge = to_decimal(0)
                # Snapshot the live SL / TP BEFORE we clear them, so the
                # Closed-tab card on the user side can still surface
                # "Trade had SL 🪙X, TP 🪙Y" — even though the live fields
                # are about to be wiped to keep reopens clean. Operator's
                # 22-May spec: user ko close trade me bhi visible rahe
                # ki SL/TP kitna laga tha.
                if pos.stop_loss is not None and pos.close_stop_loss is None:
                    pos.close_stop_loss = pos.stop_loss
                if pos.target is not None and pos.close_target is None:
                    pos.close_target = pos.target
                # Position is closing — clear any SL/TP that were on it so a
                # later re-open on the same instrument doesn't inherit stale
                # brackets from a long-gone direction. `apply_brackets` stays
                # False; the closing order's own bracket is meaningless here.
                pos.stop_loss = None
                pos.target = None
            elif (cur_qty > 0 and new_qty < 0) or (cur_qty < 0 and new_qty > 0):
                # Flipped sides — the closing leg fully cleared the original
                # direction; whatever of `signed_qty` remained opened a new
                # opposite position. Margin = the portion of the new order
                # margin that backs the remaining qty.
                pos.avg_price = Decimal128(str(price))
                # Flip — record the new active direction so the Closed-tab
                # card (and anyone else reading `opened_side`) reflects the
                # surviving leg, not the one that was just flattened.
                pos.opened_side = action
                pos.opening_quantity = abs(new_qty)
                if open_fx_rate is not None:
                    pos.open_usd_inr_rate = open_fx_rate
                flip_ratio = to_decimal(abs(new_qty)) / to_decimal(abs(signed_qty))
                new_margin_used = to_decimal(margin_used) * flip_ratio
                new_pledge = margin_pledge * flip_ratio
                # Direction flipped — old SL/TP were positioned for the OLD
                # direction (e.g. SL above entry for a SHORT). On the new
                # opposite-side position they'd be on the wrong side of the
                # new avg and self-heal would clear them anyway. Wipe up
                # front so the bracket from THIS order (if any) cleanly
                # replaces them via apply_brackets below.
                pos.stop_loss = None
                pos.target = None
                apply_brackets = True
            else:
                # Partial close on same side: scale the existing margin down
                # to the remaining quantity ratio. (The SELL order itself
                # doesn't add new locked margin — it releases existing.)
                scale = to_decimal(abs(new_qty)) / to_decimal(abs(cur_qty))
                new_margin_used = to_decimal(pos.margin_used) * scale
                new_pledge = cur_pledge * scale
                # apply_brackets stays False — the surviving position is in
                # its original direction with its original avg, so existing
                # SL/TP remain valid (if any). The closing order's bracket
                # was sized for the closing direction and would land on the
                # wrong side if we wrote it onto the surviving position.

        pos.ltp = Decimal128(str(price))
        if new_margin_used is not None:
            # Floor at 0 so accumulated rounding can't drive it negative.
            if new_margin_used < 0:
                new_margin_used = to_decimal(0)
            pos.margin_used = Decimal128(str(quantize_money(new_margin_used)))
        if new_pledge is not None:
            pos.pledge_margin = Decimal128(str(quantize_money(max(new_pledge, to_decimal(0)))))
        # Carry over SL/TP from the originating Order ONLY on paths where
        # the new order opens / extends exposure in the surviving
        # position's direction (see apply_brackets logic above). Latest
        # bracket wins over the existing one — matches Zerodha's behaviour
        # so the user can update bracket SL/TP by placing a fresh order.
        if apply_brackets:
            if stop_loss is not None:
                pos.stop_loss = Decimal128(str(stop_loss))
            if target is not None:
                pos.target = Decimal128(str(target))
        await pos.save()

    # Tracker — RECOMPUTE from the live Position rows for this
    # (user, instrument) rather than incrementally adjusting by delta_lots.
    # Delta-based updates drift over time (partial fills retried by the
    # network, position flips where signed_qty crosses zero, mid-fill
    # backend restarts, etc.) — symptom: `holding_lots=47` on an
    # instrument with NO open position, which then blocks every future
    # buy/sell because the validator reads stale lots.
    # Recomputing from the authoritative Position docs after each fill
    # turns the tracker into a derived cache that can never drift past
    # one fill. Self-heal job (see periodic reconciler) catches any
    # historical drift.
    await _recompute_tracker(
        user_id=user_id, segment_type=segment_type, token=instrument.token
    )

    # CNC also updates long-term Holding
    if product_type == ProductType.CNC:
        await _apply_holding(
            user_id=user_id,
            instrument=instrument,
            action=action,
            quantity=quantity,
            price=price,
        )

    # Notify admin dashboards — every fill (matching-engine market fill,
    # SL/TP hit, user squareoff, admin force-close) routes through here
    # so one publish at the bottom of `apply_fill` covers all of them.
    # Fire-and-forget; failures are swallowed inside `publish_admin_event`.
    try:
        from app.services.admin_events import publish_admin_event

        await publish_admin_event(
            "position_update",
            {
                "event": "fill",
                "user_id": str(user_id),
                "position_id": str(pos.id),
                "status": pos.status.value,
            },
        )
    except Exception:  # pragma: no cover
        pass

    # Same event to the user's own browser (user_ws forwards
    # `user:{id}:positions`; UserWsBridge refetches positions on it). Without
    # this a fill only reached the user's screen on the next poll — 3.5 s
    # after an order's optimistic row, up to ~3.5 s after an SL / TP /
    # stop-out close. Safe to refetch on: the trade, order and position are
    # all saved by now (matching_engine inserts the trade before apply_fill).
    try:
        from app.core.redis_client import publish

        await publish(
            f"user:{user_id}:positions",
            {
                "type": "position_update",
                "event": "fill",
                "position_id": str(pos.id),
                "status": pos.status.value,
            },
        )
    except Exception:  # pragma: no cover
        pass

    return pos


async def settle_expired_position(
    pos: Position,
    *,
    settlement_price: Decimal | None = None,
    reason: str = "EXPIRY_SETTLED",
    allow_zero: bool = False,
) -> str:
    """Force-close ONE open position whose underlying contract has expired.

    Why this exists: ``expiry_cleanup`` unsubscribes an expired contract's
    token from the live feed and marks the instrument inactive — but it
    never closed open positions in that contract. The result was *zombie*
    positions: the risk-enforcer can never price a dead/unsubscribed token,
    so it silently SKIPS SL/TP/stop-out for them every tick
    (``risk_ltp_fetch_failed`` flood), the position sits OPEN forever and
    the user's margin stays locked. This settles the position once at the
    last-known price and releases that margin.

    Unlike ``weekly_settlement`` (which carries the exposure forward by
    re-opening a fresh row), this does NOT re-open — the contract is dead —
    and it DOES release the locked margin.

    Settlement-price selection (never books at 0):
      1. explicit ``settlement_price`` arg, else
      2. live LTP if the token still ticks (first day-after sweep), else
      3. the position's own frozen ``ltp`` (last-good tick before expiry).
    Returns ``"skipped"`` if no usable (>0) price exists so a later run can
    retry; ``"settled"`` on success; ``"failed"`` on error.

    Idempotent at the caller level: operates only on OPEN rows and flips
    status→CLOSED, so a repeat sweep won't double-book.
    """
    import logging as _logging

    from app.core.exceptions import InsufficientFundsError
    from app.models.transaction import TransactionType
    from app.services import market_data_service, wallet_router, wallet_service
    from app.services.market_data_service import (
        get_usd_inr_rate,
        is_usd_quoted_segment,
    )

    log = _logging.getLogger(__name__)

    if pos.status != PositionStatus.OPEN:
        return "skipped"
    qty_signed = float(pos.quantity or 0)
    if abs(qty_signed) < 1e-9:
        return "skipped"

    token = pos.instrument.token

    # ── Resolve the settlement price ─────────────────────────────────
    settle = (
        quantize_money(to_decimal(settlement_price))
        if settlement_price is not None
        else ZERO
    )
    if settlement_price is not None and allow_zero:
        # EXPLICIT expiry settlement with a KNOWN price (option intrinsic value —
        # 0 for an out-of-the-money option that expires worthless). Honour it
        # as-is and skip the live/frozen fallback, so an OTM option books at 0
        # (buyer loses the full premium) instead of the last mark price.
        settle = max(ZERO, settle)
    else:
        if settle <= ZERO:
            # Settle on the side this position would actually EXIT on - a long
            # sells into the bid, a short buys back at the ask - not the LTP.
            # Operator: "expiry me trade LTP me close hoti hai, usko ask and bid
            # me set karo."
            #
            # The LTP is a print, not an offer. On the thin, about-to-die
            # contracts an expiry deals with, it can sit well away from either
            # side of the book, so the position was being settled at a price it
            # could not have been closed at. Same rule the carry sweep and
            # `refresh_unrealized_pnl` already use, so all three now agree.
            #
            # `_exit_price` falls back to whatever it is handed when the book is
            # missing or crossed, so the LTP stays the second choice rather than
            # the first.
            try:
                _live = quantize_money(
                    to_decimal(await market_data_service.get_ltp(token))
                )
            except Exception:  # noqa: BLE001
                _live = ZERO
            settle = quantize_money(
                await _exit_price(token, _exit_action(pos), _live)
            )
        if settle <= ZERO:
            settle = quantize_money(to_decimal(pos.ltp))
        if settle <= ZERO:
            # No usable price anywhere — never settle at 0. Leave OPEN so a
            # later run (with an admin-supplied price) can settle it.
            log.info(
                "expiry_settlement_skip_no_price pos=%s token=%s symbol=%s",
                pos.id,
                token,
                pos.instrument.symbol,
            )
            return "skipped"

    # ── Realized P&L — identical formula to matching_engine / weekly ──
    avg = to_decimal(pos.avg_price)
    closed_qty = to_decimal(abs(qty_signed))
    sign = Decimal(1) if qty_signed > 0 else Decimal(-1)
    realized = (settle - avg) * closed_qty * sign

    is_usd = is_usd_quoted_segment(pos.segment_type) or is_usd_quoted_segment(
        pos.instrument.segment
    )
    fx_rate: Decimal | None = None
    if is_usd:
        fx_rate = to_decimal(round(get_usd_inr_rate(), 4))
        realized = realized * fx_rate
    realized = quantize_money(realized)

    try:
        # 1) Release the full margin locked against this (now-dead) position.
        margin = to_decimal(pos.margin_used)
        if margin > ZERO:
            await wallet_router.release_margin(pos.user_id, pos.segment_type, margin)

        # 2) Book realized P&L. Losses past available balance fall back to
        #    force_debit → settlement_outstanding (same as the stop-out path);
        #    this is a forced close so it must complete.
        if realized != ZERO:
            narration = (
                f"Expiry settlement: {'profit' if realized > 0 else 'loss'} "
                f"on {pos.instrument.symbol}"
            )
            try:
                await wallet_router.adjust(
                    pos.user_id,
                    pos.segment_type,
                    realized,
                    transaction_type=TransactionType.PNL,
                    narration=narration,
                    reference_type="EXPIRY_SETTLEMENT",
                    reference_id=str(pos.id),
                )
            except InsufficientFundsError:
                if realized < ZERO:
                    await wallet_router.force_debit(
                        pos.user_id,
                        pos.segment_type,
                        -realized,
                        transaction_type=TransactionType.PNL,
                        narration=f"{narration} (shortfall booked to outstanding)",
                        reference_type="EXPIRY_SETTLEMENT",
                        reference_id=str(pos.id),
                    )
                else:
                    raise

        # 2b) Write the CLOSING TRADE.
        #
        # The Closed blotter is built FIFO from trades - it walks a position's
        # fills and pairs each opening one against a closing one. A settlement
        # that closes the Position without writing a closing fill leaves the
        # opening fill with nothing to pair against, so the row never renders:
        # the money moved, the position went, and the user saw no record of it.
        #
        # Operator, on CL59713825: "nifty ke expiry dikh hi nahi raha close hone
        # ke baad." Their book that day, ten contracts settled at 15:44:58 with
        # one trade each -
        #
        #     NIFTY2690823700CE   14:57:27 BUY 65 @ 21.20    <- and nothing else
        #     NIFTY2690823750CE   14:57:53 BUY 65 @ 10.50    <- and nothing else
        #
        # while the ones the carry sweep closed had both legs and showed fine.
        #
        # No brokerage: none was charged. `realized` is already booked to the
        # wallet above, and it is stamped here so the blotter renders the same
        # figure rather than recomputing against a price that no longer exists.
        try:
            import secrets as _secrets

            from app.models._base import OrderAction as _OA
            from app.models.trade import Trade as _Trade

            _close_action = _OA.SELL if qty_signed > 0 else _OA.BUY
            _notional = quantize_money(settle * closed_qty)
            _close_trade = await _Trade(
                trade_number=f"T{now_utc().strftime('%y%m%d')}{_secrets.token_hex(4).upper()}",
                order_id=None,
                user_id=pos.user_id,
                instrument=pos.instrument,
                action=_close_action,
                product_type=pos.product_type,
                quantity=float(closed_qty),
                price=Decimal128(str(settle)),
                value=Decimal128(str(_notional)),
                net_amount=Decimal128(str(_notional)),
                pnl_inr=Decimal128(str(realized)),
            ).insert()
        except Exception:  # noqa: BLE001
            # The settlement itself must still complete - a missing blotter row
            # is bad, an unsettled expired position holding margin is worse.
            _close_trade = None
            log.exception("expiry_settlement_trade_write_failed pos=%s", pos.id)

        # 2c) The house side of the close - same hooks a normal close runs.
        #
        # An expiry is a closing trade like any other, but it never passes
        # through the matching engine, so the admin book (the owning admin's
        # house result + the super admin's share) and the patti cascade never
        # saw it: the user's wallet moved and the admin's and SA's transaction
        # history said nothing. Operator, on CL41006170's BTC-260913-78000-P/C
        # settlements: "wallet se cut ho gaya hai but admin aur super admin ke
        # transaction history me dikh nahi raha". Both hooks are idempotent
        # per trade id and wrapped, so neither can stop a settlement.
        if _close_trade is not None and realized != ZERO:
            try:
                from app.models.user import User as _User

                _u = await _User.get(pos.user_id)
                if _u is not None:
                    try:
                        from app.services import patti_service

                        await patti_service.distribute_patti_on_close(
                            _u, realized, ZERO, pos.instrument.segment, str(_close_trade.id)
                        )
                    except Exception:  # noqa: BLE001
                        log.exception("expiry_patti_hook_failed pos=%s", pos.id)

                    from app.services import admin_book_service

                    _sym = (pos.instrument.symbol or "").upper()
                    _lot = int(getattr(pos.instrument, "lot_size", 0) or 0) or 1
                    await admin_book_service.distribute_on_close(
                        _u, realized, ZERO, pos.instrument.segment,
                        str(_close_trade.id),
                        order_id=None,
                        instrument_symbol=pos.instrument.symbol,
                        turnover=_notional,
                        lots=closed_qty / to_decimal(_lot),
                        option_type="CE" if _sym.endswith("CE") else "PE" if _sym.endswith("PE") else None,
                        action=_close_action.value,
                    )
            except Exception:  # noqa: BLE001
                log.exception("expiry_admin_book_hook_failed pos=%s", pos.id)

        # 3) Close the position for good (no re-open — contract is dead).
        now = now_utc()
        pos.status = PositionStatus.CLOSED
        pos.closed_at = now
        pos.close_reason = reason
        pos.ltp = Decimal128(str(settle))
        pos.realized_pnl = Decimal128(
            str(quantize_money(to_decimal(pos.realized_pnl) + realized))
        )
        pos.unrealized_pnl = Decimal128("0")
        pos.quantity = 0.0
        pos.margin_used = Decimal128("0")
        if (
            is_usd
            and fx_rate is not None
            and pos.open_usd_inr_rate is not None
            and pos.close_usd_inr_rate is None
        ):
            pos.close_usd_inr_rate = Decimal128(str(fx_rate))
        if pos.stop_loss is not None and pos.close_stop_loss is None:
            pos.close_stop_loss = pos.stop_loss
        if pos.target is not None and pos.close_target is None:
            pos.close_target = pos.target
        pos.stop_loss = None
        pos.target = None
        await pos.save()

        # 4) Tracker recompute — drift-immune (old OPEN row is now CLOSED).
        try:
            await _recompute_tracker(
                user_id=pos.user_id,
                segment_type=pos.segment_type,
                token=token,
            )
        except Exception:  # noqa: BLE001
            log.exception("expiry_settlement_tracker_recompute_failed pos=%s", pos.id)

        # 5) Best-effort UI refresh — never fail the settlement on Redis.
        try:
            from app.core.redis_client import publish

            await publish(
                f"user:{pos.user_id}:positions",
                {"type": "positions", "payload": {"reason": "expiry_settlement"}},
            )
        except Exception:  # noqa: BLE001
            pass

        log.info(
            "expiry_settlement_settled",
            extra={
                "user_id": str(pos.user_id),
                "position_id": str(pos.id),
                "symbol": pos.instrument.symbol,
                "settle_price": str(settle),
                "realized_pnl": str(realized),
                "margin_released": str(margin),
            },
        )
        return "settled"
    except Exception:  # noqa: BLE001
        log.exception(
            "expiry_settlement_failed pos=%s user=%s symbol=%s",
            pos.id,
            pos.user_id,
            pos.instrument.symbol,
        )
        return "failed"


async def _recompute_tracker(
    *,
    user_id: PydanticObjectId,
    segment_type: str,
    token: str,
) -> None:
    """Source-of-truth tracker rebuild.

    Sums the open `Position` rows for this (user, instrument) and writes
    the result into `UserPositionTracker`. Replaces the older
    `_bump_tracker` delta-increment path which drifted whenever a fill
    retry / position flip / mid-flow restart skewed the running counter
    (production symptom: BTCUSD `holding_lots=47` with zero open
    positions, blocking every subsequent order via the validator's
    holding-limit check).

    Idempotent — running it twice with the same DB state produces the
    same tracker row.
    """
    open_positions = await Position.find(
        Position.user_id == user_id,
        Position.instrument.token == token,  # type: ignore[union-attr]
        Position.status == PositionStatus.OPEN,
    ).to_list()

    intraday_lots = 0.0
    holding_lots = 0.0
    margin_blocked: Decimal = ZERO

    for p in open_positions:
        # Lot size 0 / missing on legacy rows → treat as 1 so |qty| ÷ 1
        # = qty (matches the pre-fix behaviour for those rows).
        lot_size = max(1, int(p.instrument.lot_size or 1))
        lots = abs(float(p.quantity or 0)) / lot_size
        if p.product_type == ProductType.MIS:
            intraday_lots += lots
        else:
            holding_lots += lots
        margin_blocked = add(margin_blocked, to_decimal(p.margin_used or 0))

    t = await UserPositionTracker.find_one(
        UserPositionTracker.user_id == user_id,
        UserPositionTracker.segment_type == segment_type,
        UserPositionTracker.instrument_token == token,
    )
    if t is None:
        t = UserPositionTracker(
            user_id=user_id, segment_type=segment_type, instrument_token=token
        )
    t.intraday_lots = intraday_lots
    t.holding_lots = holding_lots
    t.total_lots = intraday_lots + holding_lots
    t.margin_blocked = to_decimal128(margin_blocked)
    await t.save()


async def reconcile_all_trackers() -> dict[str, int]:
    """Platform-wide tracker reconciliation. Walks every tracker row in
    the system and rebuilds it from the live Position docs.

    Cheap because the unique index on `user_position_tracker` is
    (user_id, segment_type, instrument_token) — each recompute is one
    indexed Position query. On a system with N users and avg M tracker
    rows per user, total work is O(N·M) but each unit is sub-millisecond.

    Designed to be called by a slow background loop (15-30 min cadence)
    so any drift introduced by a bug or unexpected restart self-heals
    without operator intervention. Returns a summary the loop logs.
    """
    import logging

    log = logging.getLogger(__name__)
    trackers = await UserPositionTracker.find_all().to_list()
    scanned = 0
    repaired = 0
    deleted = 0
    for t in trackers:
        scanned += 1
        before = (t.intraday_lots, t.holding_lots)
        try:
            await _recompute_tracker(
                user_id=t.user_id,
                segment_type=t.segment_type,
                token=t.instrument_token,
            )
        except Exception:
            log.warning(
                "tracker_reconcile_failed user=%s token=%s",
                t.user_id,
                t.instrument_token,
                exc_info=True,
            )
            continue
        fresh = await UserPositionTracker.find_one(
            UserPositionTracker.user_id == t.user_id,
            UserPositionTracker.segment_type == t.segment_type,
            UserPositionTracker.instrument_token == t.instrument_token,
        )
        if fresh is None:
            continue
        if (fresh.intraday_lots, fresh.holding_lots) != before:
            repaired += 1
        if (
            fresh.intraday_lots == 0
            and fresh.holding_lots == 0
            and to_decimal(fresh.margin_blocked or 0) == ZERO
        ):
            still_open = await Position.find_one(
                Position.user_id == t.user_id,
                Position.instrument.token == fresh.instrument_token,  # type: ignore[union-attr]
                Position.status == PositionStatus.OPEN,
            )
            if still_open is None:
                await fresh.delete()
                deleted += 1
    if repaired or deleted:
        log.info(
            "tracker_reconcile scanned=%s repaired=%s deleted=%s",
            scanned,
            repaired,
            deleted,
        )
    return {"scanned": scanned, "repaired": repaired, "deleted": deleted}


_tracker_loop_stop = False


def stop_tracker_reconcile_loop() -> None:
    global _tracker_loop_stop
    _tracker_loop_stop = True


async def tracker_reconcile_loop(interval_sec: float = 900.0) -> None:
    """Background self-heal — recomputes every tracker row from positions
    every `interval_sec` (default 15 min). Catches any historical drift
    that would otherwise block users via the order validator's
    holding/intraday limit checks.

    Safe to run alongside live fills: `_recompute_tracker` is idempotent
    and races resolve to the latest Position state on its next pass.
    """
    import asyncio as _asyncio
    import logging

    log = logging.getLogger(__name__)
    log.info("tracker_reconcile_loop starting interval_sec=%s", interval_sec)
    # Initial 60-second delay so we don't fight boot-time tasks for the
    # connection pool.
    try:
        await _asyncio.sleep(60.0)
    except Exception:
        return
    while not _tracker_loop_stop:
        try:
            await reconcile_all_trackers()
            # Wallet used_margin reconcile runs alongside the tracker
            # reconcile so any drift introduced by an unexpected
            # restart / admin hard-delete / partial-close math
            # mismatch heals automatically within one cycle.
            try:
                from app.services import wallet_service as _ws

                await _ws.reconcile_all_used_margins()
            except Exception:
                log.warning(
                    "wallet_used_margin_reconcile_iteration_failed",
                    exc_info=True,
                )
        except Exception:
            log.warning("tracker_reconcile_loop_iteration_failed", exc_info=True)
        try:
            await _asyncio.sleep(interval_sec)
        except Exception:
            break


async def reconcile_trackers_for_user(user_id: PydanticObjectId) -> dict[str, int]:
    """Walk every tracker row this user owns and recompute it from the
    live Position docs. Returns a small summary so an admin endpoint /
    cron can log what was repaired.

    Two passes:
      1. Recompute existing tracker rows.
      2. Delete tracker rows that aren't referenced by any open position
         AND now show all-zeros — they're harmless but clutter the
         collection. We only delete the all-zero, no-position case to
         avoid racing with an in-flight fill that's just about to
         create the position.
    """
    trackers = await UserPositionTracker.find(
        UserPositionTracker.user_id == user_id
    ).to_list()
    repaired = 0
    deleted = 0
    for t in trackers:
        before = (t.intraday_lots, t.holding_lots)
        await _recompute_tracker(
            user_id=user_id, segment_type=t.segment_type, token=t.instrument_token
        )
        # Re-read (the helper may have flipped fields)
        fresh = await UserPositionTracker.find_one(
            UserPositionTracker.user_id == user_id,
            UserPositionTracker.segment_type == t.segment_type,
            UserPositionTracker.instrument_token == t.instrument_token,
        )
        if fresh is None:
            continue
        if (fresh.intraday_lots, fresh.holding_lots) != before:
            repaired += 1
        if (
            fresh.intraday_lots == 0
            and fresh.holding_lots == 0
            and to_decimal(fresh.margin_blocked or 0) == ZERO
        ):
            still_open = await Position.find_one(
                Position.user_id == user_id,
                Position.instrument.token == fresh.instrument_token,  # type: ignore[union-attr]
                Position.status == PositionStatus.OPEN,
            )
            if still_open is None:
                await fresh.delete()
                deleted += 1
    return {"scanned": len(trackers), "repaired": repaired, "deleted": deleted}


async def _apply_holding(
    *,
    user_id: PydanticObjectId,
    instrument: InstrumentRef,
    action: OrderAction,
    quantity: float,
    price: Decimal,
) -> None:
    h = await Holding.find_one(
        Holding.user_id == user_id, Holding.instrument.token == instrument.token  # type: ignore[union-attr]
    )
    qty_dec = to_decimal(quantity)
    if h is None:
        if action == OrderAction.BUY:
            h = Holding(
                user_id=user_id,
                instrument=instrument,
                quantity=quantity,
                avg_price=Decimal128(str(price)),
                ltp=Decimal128(str(price)),
                invested_value=Decimal128(str(quantize_money(price * qty_dec))),
                current_value=Decimal128(str(quantize_money(price * qty_dec))),
            )
            await h.insert()
        return

    if action == OrderAction.BUY:
        new_qty = h.quantity + quantity
        denom = to_decimal(max(1.0, new_qty))
        new_avg = quantize_money(
            (to_decimal(h.avg_price) * to_decimal(h.quantity) + price * qty_dec) / denom
        )
        h.quantity = new_qty
        h.avg_price = Decimal128(str(new_avg))
    else:
        # SELL — reduce
        h.quantity = max(0.0, h.quantity - quantity)

    h.ltp = Decimal128(str(price))
    h.invested_value = Decimal128(
        str(quantize_money(to_decimal(h.avg_price) * to_decimal(h.quantity)))
    )
    h.current_value = Decimal128(
        str(quantize_money(to_decimal(h.ltp) * to_decimal(h.quantity)))
    )
    pnl = sub(h.current_value, h.invested_value)
    h.pnl = Decimal128(str(pnl))
    invested = to_decimal(h.invested_value)
    h.pnl_percentage = float((pnl / invested) * 100) if invested > ZERO else 0.0
    if h.quantity == 0:
        await h.delete()
    else:
        await h.save()


def open_fill_leftovers(p: Position, trades: list[Any]) -> dict[str, float]:
    """trade_id -> the quantity of that fill that is still open, for the fills
    making up `p`. Fills fully consumed by a closing leg are absent.

    This is what makes the Active tab per-fill: one row per surviving entry,
    each with its own leftover quantity. The same answer has to serve the
    enforcer, because a stop belonging to one fill may only close that fill's
    share — closing the whole position would flatten entries the user never
    put a stop on.

    Lifecycle-scoped on `opened_at`: fills from a previous, already-closed
    lifecycle of the same instrument must not contaminate the current FIFO.
    Within the lifecycle the walk is plain FIFO — same-side fills accumulate,
    an opposite-side fill consumes the oldest of them first.

    The fallback matters as much as the walk. If scoping yields LESS open
    quantity than the position actually holds — `opened_at` shifted by an
    admin edit, a legacy row, a reopen — it claims the most recent same-side
    fills that sum to |quantity| instead. Returning too little would leave
    part of a position with no row to close it from.

    ponytail: `list_active_trades` and `close_active_trade` each still carry
    their own copy of this walk. Fold them in here when one of them next
    needs changing — three copies of a FIFO is two too many, but rewriting
    the display path today buys nothing and risks the blotter.
    """
    from datetime import datetime as _dt

    if p.quantity == 0:
        return {}
    is_long = p.quantity > 0

    def _same_side(t: Any) -> bool:
        return (is_long and t.action == OrderAction.BUY) or (
            not is_long and t.action == OrderAction.SELL
        )

    def _mine(t: Any) -> bool:
        return t.instrument.token == p.instrument.token and str(
            t.product_type.value if hasattr(t.product_type, "value") else t.product_type
        ) == str(
            p.product_type.value if hasattr(p.product_type, "value") else p.product_type
        )

    lifecycle = []
    for t in trades:
        if not _mine(t):
            continue
        t_time = t.executed_at or t.created_at
        if p.opened_at and t_time and t_time < p.opened_at:
            continue
        lifecycle.append(t)
    lifecycle.sort(key=lambda tr: tr.executed_at or _dt.min)

    fifo: list[list[Any]] = []  # [trade, remaining]
    for t in lifecycle:
        tq = float(t.quantity)
        if _same_side(t):
            fifo.append([t, tq])
        else:
            remain = tq
            for row in fifo:
                if remain <= 0:
                    break
                consume = min(row[1], remain)
                row[1] -= consume
                remain -= consume

    out = {str(t.id): clean_qty(left) for t, left in fifo if left > 1e-9}

    pos_qty = abs(float(p.quantity))
    if sum(out.values()) >= pos_qty - 1e-9:
        return out

    # Scoping came up short — claim the newest same-side fills instead.
    out = {}
    newest = sorted(
        (t for t in trades if _mine(t) and _same_side(t)),
        key=lambda tr: tr.executed_at or _dt.min,
        reverse=True,
    )
    need = pos_qty
    accum = 0.0
    for t in newest:
        if accum >= need - 1e-9:
            break
        take = clean_qty(min(float(t.quantity), need - accum))
        out[str(t.id)] = take
        accum += take
    return out


async def list_open(user_id: str | PydanticObjectId) -> list[Position]:
    # Newest-opened position FIRST so the just-entered trade lands at
    # the top of the user's Positions tab instead of the bottom.
    # User-flagged: "abhi latest position last me ja raha hai, turat
    # vale ko sabse upar rakho aur jo sabse pehle liya hoga ve last
    # me jaye". Sorting on the server (rather than re-sorting in the
    # frontend on every render) also keeps the active-trades drilldown
    # consistent with the row order shown above it.
    return await (
        Position.find(
            Position.user_id == PydanticObjectId(user_id),
            Position.status == PositionStatus.OPEN,
        )
        .sort("-opened_at")
        .to_list()
    )


async def list_closed_today(user_id: str | PydanticObjectId) -> list[Position]:
    """Closed positions blotter — returns the most recent 200 closes,
    newest first. Previously filtered by `closed_at >= IST midnight`
    which silently hid positions closed yesterday or earlier, so the
    Closed tab rendered empty for traders who hadn't closed anything
    today. We keep the legacy name to avoid touching every caller,
    but the implementation is now date-agnostic.

    A trader who actively wants only "today" already has the dashboard
    Today's P&L cards + the realized window on /reports/pnl, so
    surfacing ALL closes here is the more useful default.
    """
    return await (
        Position.find(
            Position.user_id == PydanticObjectId(user_id),
            Position.status == PositionStatus.CLOSED,
        )
        .sort("-closed_at")
        .limit(200)
        .to_list()
    )


async def list_closed_trade_events(
    user_id: str | PydanticObjectId,
    *,
    limit: int = 200,
) -> list[dict]:
    """Per-close blotter rows reconstructed from the trade tape.

    The Closed tab used to list CLOSED *positions* only, so a PARTIAL
    close (sell 2 of 5 lots) never showed — the position stayed OPEN and
    only surfaced once it hit qty 0. This walks the user's trades in
    chronological order, mirroring ``apply_fill``'s avg / pyramid / flip
    accounting, and emits ONE event per closing fill (partial OR full).

    The money numbers (realized P&L, brokerage) are taken DIRECTLY from
    the stored ``Trade.pnl_inr`` / ``total_charges`` so they stay frozen
    exactly as booked at fill time — we never recompute P&L here. The
    FIFO walk is only used to recover each close's entry ``avg_price`` and
    the lifecycle ``opened_at`` for display.

    Returns newest-first, capped at ``limit``. Each element is a
    self-contained dict the API layer formats into its row shape.
    """
    from app.models.trade import Trade

    # Fetch the most-recent 3 000 trades (newest-first) then reverse for the
    # chronological FIFO walk below. 3 000 covers ~200 closed events even for
    # heavy traders (avg 5–15 fills per lifecycle). Loading the entire tape is
    # O(T) and blocks for 1–2 s on accounts with 10 000+ trades.
    trades = await (
        Trade.find(Trade.user_id == PydanticObjectId(user_id))
        .sort("-executed_at")
        .limit(3000)
        .to_list()
    )
    trades.reverse()  # chronological order for FIFO walk
    if not trades:
        return []

    # Per (token, product_type) running lifecycle state.
    state: dict[tuple[str, str], dict[str, Any]] = {}
    events: list[dict] = []

    def _trade_charge(tr: Any) -> float:
        """Total brokerage stamped on a trade (close + other charges),
        falling back to the raw brokerage field for very old rows."""
        try:
            return float(
                str(getattr(tr, "total_charges", None) or getattr(tr, "brokerage", None) or 0)
            )
        except (TypeError, ValueError):
            return 0.0

    for t in trades:
        key = (t.instrument.token, t.product_type.value)
        qty = abs(float(t.quantity))
        if qty <= 0:
            continue
        price = float(str(t.price))
        signed = qty if t.action == OrderAction.BUY else -qty
        st = state.get(key)

        if st is None or abs(st["qty"]) < 1e-9:
            # Fresh open (or re-open on a flat lifecycle).
            state[key] = {
                "qty": signed,
                "avg": price,
                "opened_at": t.executed_at,
                # Opening-leg brokerage pool — accumulated on open / pyramid
                # fills and allocated proportionally to each closing fill so
                # the user's Closed-tab P&L nets the FULL lifecycle brokerage
                # (open + close), matching the admin Positions view exactly.
                "open_brk": _trade_charge(t),
                "open_qty": qty,
            }
            continue

        cur = st["qty"]
        same_side = (cur > 0 and signed > 0) or (cur < 0 and signed < 0)
        if same_side:
            # Pyramiding — weighted-average the entry, keep opened_at.
            denom = abs(cur) + abs(signed)
            st["avg"] = (
                (st["avg"] * abs(cur) + price * abs(signed)) / denom
                if denom
                else price
            )
            st["qty"] = cur + signed
            st["open_brk"] = float(st.get("open_brk", 0.0)) + _trade_charge(t)
            st["open_qty"] = float(st.get("open_qty", abs(cur))) + qty
            continue

        # Opposite side → this fill closes (this trade carries pnl_inr for
        # exactly the closed portion).
        closed_qty = min(abs(cur), qty)
        # Allocate a proportional slice of the still-unconsumed opening
        # brokerage to THIS closing fill. Summed across every closing fill
        # of a fully-closed lifecycle this equals the total opening
        # brokerage, so user_net = gross − (open + close brokerage) ==
        # admin Net P&L. Partial closes carry only their pro-rata slice.
        open_qty_pool = float(st.get("open_qty", abs(cur))) or abs(cur)
        open_brk_pool = float(st.get("open_brk", 0.0))
        open_brk_alloc = (
            open_brk_pool * (closed_qty / open_qty_pool) if open_qty_pool > 0 else 0.0
        )
        events.append(
            {
                "trade": t,
                "entry_avg": st["avg"],
                "opened_at": st["opened_at"],
                "closed_qty": closed_qty,
                "close_price": price,
                # Direction the user originally held (BUY = long, SELL = short).
                "opened_side": OrderAction.BUY.value if cur > 0 else OrderAction.SELL.value,
                # Pro-rata opening-leg brokerage for the closed quantity.
                "open_brokerage_alloc": open_brk_alloc,
            }
        )
        # Drain the consumed slice from the opening pool.
        st["open_brk"] = max(0.0, open_brk_pool - open_brk_alloc)
        st["open_qty"] = max(0.0, open_qty_pool - closed_qty)
        new_qty = cur + signed
        if abs(new_qty) < 1e-9:
            st["qty"] = 0.0
        elif (cur > 0) != (new_qty > 0):
            # Flipped — leftover opens a fresh opposite-direction lifecycle.
            # The flip fill's brokerage was booked as a CLOSE charge above,
            # so the new leg starts with an empty opening-brokerage pool.
            st["qty"] = new_qty
            st["avg"] = price
            st["opened_at"] = t.executed_at
            st["open_brk"] = 0.0
            st["open_qty"] = abs(new_qty)
        else:
            # Partial close — surviving leg keeps its avg + opened_at.
            st["qty"] = new_qty

    events.reverse()  # newest-first
    return events[:limit]


async def resync_closed_position_fills(position: Position) -> int:
    """Push an admin-edited CLOSED position's prices/P&L back onto its
    underlying Trade fills so the user-facing Closed blotter reflects it.

    WHY: the user "Closed" tab is rebuilt FIFO from `Trade` documents
    (entry = opening fill price, close = closing fill price, realised =
    (close-entry)*qty). `admin_edit_position` only rewrites the `Position`
    doc + a wallet REVERSAL — it never touched the fills, so an admin's
    open/close-price correction showed on the admin Position view but the
    user's history kept the OLD price/P&L. This syncs the fills.

    Targeting (no Position→Trade FK exists): fills for the same
    (user, token, product_type) executed inside the position's
    [opened_at, closed_at] window (±10s slack). Opening fills (pnl_inr is
    None) take the new avg_price; closing fills (pnl_inr set) take the new
    close price and a recomputed pnl_inr so P&L-based consumers (reports,
    reopen unwind) stay aligned. Best-effort — returns the number of fills
    updated; the caller logs and never lets a miss fail the edit.
    """
    from datetime import timedelta
    from app.models.trade import Trade
    from app.services import market_data_service as _mds

    if position.opened_at is None or position.closed_at is None:
        return 0

    lo = position.opened_at - timedelta(seconds=10)
    hi = position.closed_at + timedelta(seconds=10)
    trades = await Trade.find(
        {
            "user_id": position.user_id,
            "instrument.token": position.instrument.token,
            "product_type": position.product_type.value,
            "executed_at": {"$gte": lo, "$lte": hi},
        }
    ).to_list()
    if not trades:
        return 0

    new_avg = to_decimal(position.avg_price)
    new_close = to_decimal(position.ltp)
    opened_side = str(getattr(position, "opened_side", None) or "BUY").upper()
    sign = Decimal(1) if opened_side == "BUY" else Decimal(-1)

    # Mirror the admin recalc's FX basis: USD-quoted segments book P&L in
    # INR using the rate snapshotted at open (fallback to the live rate).
    is_usd = _mds.is_usd_quoted_segment(position.segment_type) or _mds.is_usd_quoted_segment(
        position.instrument.segment
    )
    fx = to_decimal(position.open_usd_inr_rate or _mds.get_usd_inr_rate()) if is_usd else Decimal(1)

    updated = 0
    for t in trades:
        qty = abs(to_decimal(t.quantity))
        if t.pnl_inr is None:
            # Opening fill → new entry price.
            t.price = to_decimal128(new_avg)
            t.value = to_decimal128(new_avg * to_decimal(t.quantity))
        else:
            # Closing fill → new close price + recomputed realised. Keep the
            # fill's own brokerage; pnl_inr stays net of the close leg to
            # match the matching-engine convention.
            gross = (new_close - new_avg) * qty * sign * fx
            close_brk = to_decimal(t.total_charges or t.brokerage or 0)
            t.price = to_decimal128(new_close)
            t.value = to_decimal128(new_close * to_decimal(t.quantity))
            t.pnl_inr = to_decimal128(quantize_money(gross - close_brk))
        await t.save()
        updated += 1
    return updated


async def list_closed_trade_events_fifo(
    user_id: str | PydanticObjectId,
    *,
    skip: int = 0,
    limit: int = 25,
) -> tuple[list[dict], int]:
    """FIFO per-opening-fill closed blotter.

    Unlike ``list_closed_trade_events`` (which uses a running weighted-avg),
    this function tracks a QUEUE of individual opening fills per instrument.
    When a closing trade fires, it is matched FIFO against the queue and
    produces ONE output row per (opening-fill × closing-fill) pairing.

    Example — user holds:
        Fill A: BUY 100 @ 4339.89
        Fill B: BUY 100 @ 4339.99
    User sells 150 qty → two rows:
        Row 1: 100 @ entry 4339.89 → close px
        Row 2:  50 @ entry 4339.99 → close px

    P&L per row = (close_price - entry_price) × qty  (for BUY positions).
    Brokerage is split proportionally across the sub-rows that a single
    closing trade produces.

    Returns (page_events, total_count) — newest-close-first, paginated.
    """
    from collections import deque
    from app.models.trade import Trade

    trades = await (
        Trade.find(Trade.user_id == PydanticObjectId(user_id))
        .sort("-executed_at")
        .limit(3000)
        .to_list()
    )
    trades.reverse()  # chronological for FIFO walk
    if not trades:
        return [], 0

    # Load this user's CLOSED Position docs ONCE — used to (a) interleave
    # WEEKLY_SETTLEMENT boundaries into the FIFO walk below and (b) enrich
    # the trade-derived events with close_reason. The Saturday mark-to-market
    # engine closes each open Position and re-opens an identical one at the
    # settlement price but writes NO Trade rows, so the FIFO walk can't see
    # those closes on its own.
    from datetime import datetime as _datetime
    from app.models.position import Position, PositionStatus

    closed_pos = await Position.find(
        Position.user_id == PydanticObjectId(user_id),
        Position.status == PositionStatus.CLOSED,
    ).to_list()

    def _naive(dt: Any) -> Any:
        return dt.replace(tzinfo=None) if dt else _datetime.min

    # One boundary per WEEKLY_SETTLEMENT close, to be merged into the walk.
    _settle_boundaries: list[dict] = []
    for _p in closed_pos:
        if _p.close_reason != "WEEKLY_SETTLEMENT" or not _p.closed_at:
            continue
        # quantity is left intact on a settlement close; fall back to
        # opening_quantity for any legacy/edited row that zeroed it.
        _sq = abs(float(_p.quantity or 0)) or abs(
            float(getattr(_p, "opening_quantity", 0) or 0)
        )
        if _sq <= 0:
            continue
        _sside = (
            _p.opened_side.value
            if getattr(_p, "opened_side", None) is not None
            else ("BUY" if float(_p.quantity or 0) >= 0 else "SELL")
        )
        _settle_boundaries.append({
            "ts": _p.closed_at,
            "key": (_p.instrument.token, _p.product_type.value),
            "entry_price": float(str(_p.avg_price)),  # this cycle's entry
            "settle_price": float(str(_p.ltp)),       # settlement LTP = new avg
            "qty": _sq,
            "side": _sside,
            "instrument": _p.instrument,
            "product_type": _p.product_type,
            "pid": _p.id,
        })

    def _charge(tr: Any) -> float:
        try:
            return float(
                str(getattr(tr, "total_charges", None) or getattr(tr, "brokerage", None) or 0)
            )
        except Exception:
            return 0.0

    def _booked_brk(tr: Any) -> float:
        """What the engine took off pnl_inr: brokerage only, not other charges."""
        try:
            return float(str(getattr(tr, "brokerage", None) or 0))
        except Exception:
            return 0.0

    # A fill belongs to the position it built, and that position's product can
    # change after the fill: an MIS position rolled to carry at the close stays
    # NRML from then on, while its opening Trade still says MIS. Keyed by the
    # Trade's own product, that fill sat in the MIS queue for ever — the weekly
    # settlement reset (NRML) never cleared it — and weeks later paired with an
    # unrelated MIS close. GOLDTEN26OCTFUT, 23 Oct: an 11:27 close at 141,399
    # was shown against a 9 Oct 150,392 entry (−8,993) and the 18:52 close
    # against 141,552 instead of 141,606. So queue a fill under its position's
    # product when exactly one of the token's positions spans the fill.
    from datetime import timedelta as _td

    _spans: dict[str, list[tuple]] = {}
    for _p in await Position.find(Position.user_id == PydanticObjectId(user_id)).to_list():
        if not getattr(_p, "opened_at", None):
            continue
        _spans.setdefault(_p.instrument.token, []).append((
            _naive(_p.opened_at) - _td(seconds=2),
            _naive(_p.closed_at) + _td(seconds=2) if _p.closed_at else _datetime.max,
            _p.product_type.value,
        ))

    def _queue_key(tr: Any) -> tuple[str, str]:
        own = tr.product_type.value
        ts = _naive(tr.executed_at)
        held = {pt for lo, hi, pt in _spans.get(tr.instrument.token, ()) if lo <= ts <= hi}
        if own in held or len(held) != 1:
            return (tr.instrument.token, own)
        return (tr.instrument.token, next(iter(held)))

    # Per (token, product_type): deque of open fills (front = oldest = next to close).
    # Each fill: {"price": float, "qty": float, "opened_at": datetime, "side": "BUY"|"SELL"}
    open_queues: dict[tuple[str, str], deque] = {}
    events: list[dict] = []

    # Merge real trades with settlement boundaries into ONE chronological
    # stream. A weekly settlement = "close the whole position at the
    # settlement price, then re-open it there", so when the walk reaches one
    # we (1) emit its closed-blotter row and (2) reset that token's FIFO
    # basis to the settlement price. Without the reset, a later manual close
    # would pair against the now-stale ORIGINAL entry and report inflated,
    # double-counted P&L (the settlement row + an over-stated close row).
    # The (ts, kind-order, index) sort key avoids ever comparing the raw
    # Trade objects (which aren't orderable).
    _timeline: list[tuple] = []
    for _i, t in enumerate(trades):
        _timeline.append((_naive(t.executed_at), 0, _i, "trade", t))
    for _i, b in enumerate(_settle_boundaries):
        _timeline.append((_naive(b["ts"]), 1, _i, "settle", b))
    _timeline.sort(key=lambda x: (x[0], x[1], x[2]))

    for _ts, _ord, _idx, _kind, _obj in _timeline:
        if _kind == "settle":
            b = _obj
            sign = 1.0 if b["side"] == "BUY" else -1.0
            # Same gross formula the trade-FIFO path uses (no FX — closed
            # rows render P&L raw, matching the rest of this blotter).
            gross = (b["settle_price"] - b["entry_price"]) * b["qty"] * sign
            events.append({
                "_row_id": f"wsettle_{b['pid']}",
                "_closed_at": b["ts"],
                "_superseded": False,
                "instrument": b["instrument"],
                "product_type": b["product_type"],
                "opened_side": b["side"],
                "entry_price": b["entry_price"],
                "close_price": b["settle_price"],
                "qty": b["qty"],
                "gross_pnl": gross,
                "brokerage": 0.0,  # weekly settlement charges no brokerage
                "opened_at": b["ts"],
                "closed_at": b["ts"],
                "instrument_token": b["key"][0],
                "close_reason": "WEEKLY_SETTLEMENT",
            })
            # Reset the FIFO basis: the original opening fills are now closed
            # out by this settlement; the position carries on from the
            # settlement price. Clear the queue and reseed one fill there so
            # the next close prices off the settlement price.
            _sq = open_queues.setdefault(b["key"], deque())
            _sq.clear()
            _sq.append({
                "price": b["settle_price"],
                "qty": b["qty"],
                "opened_at": b["ts"],
                "side": b["side"],
                "open_brk": 0.0,
                "original_qty": b["qty"],
            })
            continue

        t = _obj
        key = _queue_key(t)
        qty = abs(float(t.quantity))
        if qty <= 0:
            continue
        price = float(str(t.price))
        is_buy = t.action == OrderAction.BUY
        side_str = "BUY" if is_buy else "SELL"

        q = open_queues.setdefault(key, deque())

        # Cross-product-type fallback: admin force-closes sometimes record
        # the closing fill with a different product_type than the opening fill
        # (e.g. MIS open closed as NRML). The exact (token, product_type) queue
        # is empty, but another queue for the same token has the open position.
        # Only kick in when pnl_inr is set (definitive closing signal).
        if not q and t.pnl_inr is not None:
            alt_key = next(
                (k for k in open_queues if k[0] == t.instrument.token and open_queues[k]),
                None,
            )
            if alt_key:
                q = open_queues[alt_key]

        # Primary signal: pnl_inr set = closing fill; None = opening fill.
        # Fallback: if pnl_inr is None but queue has the OPPOSITE side,
        # treat as a closing fill whose pnl_inr the matching engine missed
        # (e.g. partial close recorded without pnl_inr due to an engine bug).
        queue_side = q[0]["side"] if q else None
        is_closing = t.pnl_inr is not None or (
            queue_side is not None and queue_side != side_str
        )

        if not is_closing:
            q.append({
                "price": price,
                "qty": qty,
                "opened_at": t.executed_at,
                "side": side_str,
                "open_brk": _charge(t),  # stored for pro-rata allocation on close
                "original_qty": qty,     # original fill qty for correct pro-rata on partial closes
            })
            continue

        # ── Closing fill: consume from queue ─────────────────────────────
        if not q:
            # Queue is empty — no opening fill to pair against. This is the
            # EXPECTED state after an admin REOPEN: reopen flips the position
            # back to OPEN reusing the original entry but writes NO new
            # opening Trade, so the earlier stop-out / square-off closes
            # already drained the FIFO queue. When the user then closes the
            # reopened position the closing fill lands here with an empty
            # queue. The old code `continue`d — silently dropping the
            # re-close — so a profitable reopen→close (operator: "wallet me
            # +profit aaya par history me nahi dikha") never appeared in the
            # Closed blotter even though the wallet booked it.
            #
            # Recover the entry price ALGEBRAICALLY from the trade itself —
            # no Position lookup needed and it's exact: the matching engine
            # stores pnl_inr = raw_gross - brokerage, and
            #   raw_gross = (close - entry) * qty   for a long  (closed by SELL)
            #   raw_gross = (entry - close) * qty   for a short (closed by BUY)
            # so `entry` falls straight out. price>0 guards the phantom
            # zero-priced fills the matching engine sometimes writes.
            if t.pnl_inr is not None and qty > 0 and price > 0:
                close_brk = _charge(t)
                gross = float(str(t.pnl_inr)) + _booked_brk(t)  # back out brokerage → raw gross
                # The closing action is the OPPOSITE of the opening side.
                opened_side = "SELL" if is_buy else "BUY"
                if opened_side == "BUY":
                    entry_price = price - (gross / qty)
                else:
                    entry_price = price + (gross / qty)
                events.append({
                    "_row_id": f"fifo_{t.id}_0",
                    "_closed_at": t.executed_at,
                    "_superseded": getattr(t, "superseded_by_reopen", False),
                    "instrument": t.instrument,
                    "product_type": t.product_type,
                    "opened_side": opened_side,
                    "entry_price": entry_price,
                    "close_price": price,
                    "qty": qty,
                    "gross_pnl": gross,
                    "brokerage": close_brk,
                    # No surviving opening-fill timestamp for a reopened cycle
                    # — fall back to the close time so the row still renders.
                    "opened_at": t.executed_at,
                    "closed_at": t.executed_at,
                    "instrument_token": t.instrument.token,
                    "_order_id": getattr(t, "order_id", None),
                })
            continue

        close_brk = _charge(t)
        remaining = qty
        sub_idx = 0
        rows_t: list[dict] = []

        while remaining > 1e-9 and q:
            front = q[0]
            consume = min(front["qty"], remaining)

            # Gross P&L for this (opening-fill × closing-fill) pairing
            if front["side"] == "BUY":
                gross = (price - front["price"]) * consume   # long close
            else:
                gross = (front["price"] - price) * consume   # short close

            # Total brokerage = pro-rata open-leg + pro-rata close-leg
            orig_qty = front.get("original_qty") or consume
            open_brk_alloc = front.get("open_brk", 0.0) * (consume / orig_qty) if orig_qty > 0 else 0.0
            close_brk_alloc = close_brk * (consume / qty) if qty > 0 else 0.0
            brk_alloc = open_brk_alloc + close_brk_alloc

            rows_t.append({
                "_row_id": f"fifo_{t.id}_{sub_idx}",
                "_closed_at": t.executed_at,
                "_superseded": getattr(t, "superseded_by_reopen", False),
                "instrument": t.instrument,
                "product_type": t.product_type,
                "opened_side": front["side"],
                "entry_price": front["price"],
                "close_price": price,
                "qty": clean_qty(consume),
                "gross_pnl": gross,
                "brokerage": brk_alloc,
                "opened_at": front["opened_at"],
                "closed_at": t.executed_at,
                "instrument_token": t.instrument.token,
                "_order_id": getattr(t, "order_id", None),
            })

            front["qty"] -= consume
            remaining -= consume
            sub_idx += 1

            if front["qty"] < 1e-9:
                q.popleft()

        # Show what the books show. The engine realises a close against the
        # position's AVERAGE price — that is what reached the client's wallet,
        # the ledger and the house's My Wallet — while this queue pairs lots
        # FIFO. So one close read +2,758 here and +1,608.16 in the ledger
        # (CL22471117, SILVERMIC 28 Oct 20:13) and the super admin saw two
        # P&Ls for one trade. One row per closing fill, at the booked P&L, with
        # the entry it implies; the queue still supplies open time and the
        # open-leg brokerage.
        if rows_t and t.pnl_inr is not None:
            closed_qty = sum(r["qty"] for r in rows_t)
            gross = float(str(t.pnl_inr)) + _booked_brk(t)
            side = rows_t[0]["opened_side"]
            rows_t = [{
                **rows_t[0],
                "_row_id": f"fifo_{t.id}_0",
                "entry_price": price - gross / closed_qty if side == "BUY" else price + gross / closed_qty,
                "qty": clean_qty(closed_qty),
                "gross_pnl": gross,
                "brokerage": sum(r["brokerage"] for r in rows_t),
            }]
        events.extend(rows_t)

    # Drop closing fills an admin REOPEN/DELETE later undid. They stay in the
    # collection (audit) and were processed above so the FIFO pairing of the
    # SURVIVING fills stayed correct (each undone close still consumed its
    # opening fill in order) — but they must not render, otherwise a
    # reopened-then-reclosed position shows every intermediate close instead
    # of just its final one. This makes the user Closed blotter match the
    # admin Position-doc view.
    events = [e for e in events if not e.get("_superseded")]

    # Enrich events with close_reason from Position documents so the user
    # panel can distinguish STOP_OUT / SL_HIT / TP_HIT from USER closes.
    # The FIFO loop only touches Trade records; close_reason lives on Position.
    # (Settlement events were already stamped WEEKLY_SETTLEMENT inline above;
    # the 30s match below leaves them untouched.)
    if events:
        # (token, product_type) → [(closed_at, close_reason), ...]
        _pos_map: dict[tuple, list] = {}
        for _p in closed_pos:
            _k = (_p.instrument.token, _p.product_type.value)
            if _p.closed_at:
                _pos_map.setdefault(_k, []).append((_p.closed_at, _p.close_reason or "USER"))
        for ev in events:
            if ev.get("close_reason"):
                continue  # already set (e.g. inline settlement rows)
            _k = (ev["instrument_token"], ev["product_type"].value)
            _entries = _pos_map.get(_k)
            if _entries:
                _cat = ev["closed_at"]
                _best = min(
                    _entries,
                    key=lambda x: abs((x[0].replace(tzinfo=None) - _cat.replace(tzinfo=None)).total_seconds()),
                )
                if abs((_best[0].replace(tzinfo=None) - _cat.replace(tzinfo=None)).total_seconds()) < 30:
                    ev["close_reason"] = _best[1]

        # A close that left the position open (a partial square-off, a carry
        # trim) has no closed Position to match, and an order the system placed
        # says so itself. Ask the closing order for anything still unexplained,
        # so the row does not fall back to "USER".
        _ask = {ev["_order_id"] for ev in events
                if ev.get("_order_id") and (ev.get("close_reason") or "USER") == "USER"}
        if _ask:
            from app.models.order import Order as _Order

            def _why(o) -> str | None:
                # Only what the order states for itself. The coarse fallback in
                # `order_reason_code` reads ANY square-off as "AUTO", and the
                # user's own Close button sends is_squareoff too — so a manual
                # close turned into "AUTO" (CL97486914, 23 Nov 20:34).
                if o.close_reason:
                    return str(o.close_reason).upper()
                if o.is_squareoff and (o.placed_from or "").upper() == "INTRADAY_ROLLOVER":
                    return "CARRY_FORWARD"
                return None

            _by_id = {o.id: _why(o) for o in await _Order.find({"_id": {"$in": list(_ask)}}).to_list()}
            for ev in events:
                _r = _by_id.get(ev.get("_order_id"))
                if _r and (ev.get("close_reason") or "USER") == "USER":
                    ev["close_reason"] = _r

    # Newest-close first. Sort explicitly because the list mixes trade-derived
    # events with inline settlement events that were emitted at their own
    # timestamps — the old `events.reverse()` only worked for a purely
    # chronological list.
    def _close_sort_key(e: dict) -> Any:
        c = e.get("_closed_at")
        return c.replace(tzinfo=None) if c else _datetime.min

    events.sort(key=_close_sort_key, reverse=True)
    total = len(events)
    return events[skip : skip + limit], total


async def close_side_mark(
    token: str, is_long: bool, ltp: Any, quote: dict | None = None
) -> Decimal:
    """The price an open position would close at right now: the BID for a long
    (closed by selling), the ASK for a short — the last traded price when that
    side is not published (illiquid / equity snapshots).

    ONE rule for every screen that marks an open position — the positions
    table, the per-fill Active Trades table and the risk enforcer. Active
    Trades used to mark at the last traded price while Positions marked at
    bid/ask, so the same open trade showed two "current" prices and two P&Ls.
    """
    mark = to_decimal(ltp)
    try:
        if quote is None:
            from app.services.market_data_service import get_quote

            quote = await get_quote(token)
        side_raw = quote.get("bid") if is_long else quote.get("ask")
        side = to_decimal(side_raw) if side_raw not in (None, 0, "0") else None
        if side is not None and side > 0:
            return side
    except Exception:  # noqa: BLE001 — a quote miss keeps the last price
        pass
    return mark


async def refresh_unrealized_pnl(
    position: Position,
    ltp: Decimal,
    *,
    prefetched_quote: dict | None = None,
) -> Position:
    """Mark unrealised P&L against the CLOSE-side price.

    A long is closed by SELLING (hits the bid); a short by BUYING (hits the
    ask). So mark-to-market must use the bid for longs and the ask for
    shorts — the price the user would actually realise right now. The
    last-traded LTP can lag the live quote on thin contracts (MCX silver /
    crude) and overstate the move; that mismatch made a SILVERM long show
    🪙-11,621 (against a lagging LTP) when the live bid implied only 🪙-4,535
    (CL62329114 / PANKAJ).

    The quote is cached (700 ms TTL) and the caller's get_ltp fan-out
    already populated it this tick, so the extra get_quote is ~free. Falls
    back to `ltp` when the close side isn't published (illiquid / equity
    feeds with no depth).

    NOTE: there is NO USD→INR conversion. `is_usd_quoted_segment` returns
    False platform-wide (operator spec: Infoway prices are treated as INR
    directly), so the old `× usd_inr_rate` branch was already dead and is
    removed.

    ── Zero-mark guard ── A missing tick / stale cache / failed fetch can
    hand us `ltp == 0`. `(0 - avg) × qty` would then equal the WHOLE
    notional and the risk enforcer would read a colossal phantom drawdown
    (21-May COPPER incident, loss_pct 9124 %). On a non-positive mark we
    leave the last good values and let the next valid tick refresh them.
    """
    if ltp is None or to_decimal(ltp) <= 0:
        return position

    qty = to_decimal(position.quantity)
    # `prefetched_quote` lets the risk enforcer pass in the WS-state dict
    # directly (zero network), bypassing get_quote / _overlay_all / REST.
    mark = await close_side_mark(position.instrument.token, qty > 0, ltp, prefetched_quote)

    # ── Banned security → FREEZE P&L at the ban-time price ─────────
    # A super-admin ban makes the position close-only and locks its mark at the
    # freeze price captured when the ban was applied, so its unrealized P&L
    # stops moving (+/- frozen) until the user closes it.
    try:
        from app.services import banned_security_service

        _fp = await banned_security_service.freeze_price_for_position(position)
        if _fp is not None:
            mark = _fp
    except Exception:  # noqa: BLE001 — freeze must never break the mark refresh
        pass

    position.ltp = Decimal128(str(mark))
    pnl = (mark - to_decimal(position.avg_price)) * qty
    position.unrealized_pnl = Decimal128(str(quantize_money(pnl)))
    return position


async def list_holdings(user_id: str | PydanticObjectId) -> list[Holding]:
    return await Holding.find(Holding.user_id == PydanticObjectId(user_id)).to_list()


# ── Intraday → carryforward auto-rollover ───────────────────────────
async def _charge_carry_forward(pos, s: dict) -> None:
    """Debit the segment's carry-forward charge — % of the position's notional —
    for holding it overnight. Called once per position per rollover (both a
    MIS→NRML conversion and an already-NRML carry). No-op when the % is 0."""
    import logging as _lg

    try:
        pct = float((s or {}).get("carry_forward_charge_percent") or 0.0)
    except (TypeError, ValueError):
        pct = 0.0
    if pct <= 0:
        return
    try:
        from app.models.transaction import TransactionType
        from app.services import wallet_router

        price = to_decimal(pos.ltp)
        if price <= ZERO:
            price = to_decimal(pos.avg_price)
        notional = abs(to_decimal(pos.quantity)) * price
        charge = quantize_money(notional * to_decimal(pct) / to_decimal(100))
        if charge <= ZERO:
            return
        await wallet_router.adjust(
            pos.user_id,
            pos.segment_type,
            -charge,
            transaction_type=TransactionType.ADJUSTMENT,
            narration=f"Carry-forward charge {pct:g}% · {pos.instrument.symbol}",
        )
        _lg.getLogger(__name__).info(
            "carry_forward_charged user=%s sym=%s pct=%s charge=%s",
            pos.user_id, pos.instrument.symbol, pct, charge,
        )
    except Exception:
        _lg.getLogger(__name__).exception(
            "carry_forward_charge_failed pos=%s", getattr(pos, "id", None)
        )


def _opt_type_of(symbol: str | None) -> str | None:
    """CE / PE from a tradingsymbol, or None when it is not an option.

    `InstrumentRef` carries no option_type, and the resolver needs one to apply
    the admin's per-side option overrides. The digit test before the suffix
    keeps a stock that merely ends in those letters out of the option path.
    """
    s = (symbol or "").upper()
    if len(s) < 3 or not s[-3].isdigit():
        return None
    return "CE" if s.endswith("CE") else "PE" if s.endswith("PE") else None


async def _strikes_for(rows: list) -> dict[str, Decimal]:
    """token -> strike for the option legs in `rows`, in ONE query.

    Option-WRITING margin sits on the strike notional, and `InstrumentRef` does
    not carry the strike, so without this the carry maths has nothing to
    compute from. Missing / NULL strikes fall back to parsing the symbol,
    exactly as the order validator does for the same reason.
    """
    out: dict[str, Decimal] = {}
    tokens = [p.instrument.token for p in rows if _opt_type_of(p.instrument.symbol)]
    if not tokens:
        return out
    try:
        from app.models.instrument import Instrument

        for _i in await Instrument.find({"token": {"$in": tokens}}).to_list():
            try:
                k = to_decimal(str(_i.strike or 0))
            except Exception:  # noqa: BLE001
                k = to_decimal(0)
            if k > 0:
                out[str(_i.token)] = k
    except Exception:  # noqa: BLE001 — a lookup miss must not wedge the rollover
        import logging as _lg

        _lg.getLogger(__name__).warning("carry_strike_lookup_failed", exc_info=True)

    from app.services.order_validator import _strike_from_symbol

    for pos in rows:
        t = str(pos.instrument.token)
        if t in out or not _opt_type_of(pos.instrument.symbol):
            continue
        k = _strike_from_symbol(pos.instrument.symbol)
        if k:
            out[t] = to_decimal(k)
    return out


def overnight_margin(
    s: dict,
    *,
    qty: Decimal,
    mark: Decimal,
    lot_size: int,
    strike: Decimal = ZERO,
    is_usd: bool = False,
) -> Decimal:
    """What it costs to hold `qty` overnight, priced at the CURRENT market.

    ONE formula for the carry, because there used to be two and they disagreed:
    the FIFO planner decided how much to square using the live mark, then the
    executor re-locked using `avg_price`. Neither of them had a `strike_pct`
    branch, so a written option was margined on the PREMIUM it collected rather
    than on the strike it is exposed to:

        COPPER26SEP1400CE  qty 1430  strike 1400  premium 13.99
          planner saw    1430 x 13.99          =   20,005.70
          really needs   1430 x 1400 x 0.08    = 1,60,160.00

    Eight times too small, per written leg. `need` came out far under the truth,
    so the plan squared far too little and the wallet carried positions it could
    not back. Operator, with the arithmetic: total requirement 21.2L against a
    10.5L wallet should have squared Silver whole plus ~79 of 100 Gold; it
    squared Silver plus 46 Gold and carried the rest uncovered.

    `mark` is the live price, never the entry: entry is a fact about the past,
    and what this answers is what tonight costs. The caller passes its own
    fallback chain (live -> last stored mark -> avg) so a dead feed at the close
    still prices something real.

    Mirrors `order_validator`, which is what locked the money in the first
    place — including its skip of the USD conversion for fixed and strike_pct.
    """
    mode = s.get("margin_calc_mode") or "times"
    fixed = to_decimal(s.get("overnight_fixed_margin_per_lot") or 0)
    rate = to_decimal(s.get("overnight_strike_margin_rate") or 0)

    if mode == "fixed" and fixed > 0:
        # Admin-typed rupees per lot; already INR, no conversion.
        return quantize_money(fixed * (qty / to_decimal(max(1, lot_size))))

    if mode == "strike_pct" and strike > 0 and rate > 0:
        return quantize_money(qty * strike * rate)

    if mode == "strike_pct":
        # Falling through to the generic path under-margins a written option,
        # which is the bug above. Squaring somebody off over a missing catalog
        # field would be worse, so it falls through — but never silently.
        import logging as _lg

        _lg.getLogger(__name__).warning(
            "carry_strike_margin_unresolved strike=%s rate=%s", strike, rate
        )

    pct = to_decimal(s.get("overnight_margin_percentage") or 100.0) / to_decimal(100)
    lev = to_decimal(s.get("overnight_leverage") or 1.0) or to_decimal(1)
    m = qty * mark * pct / lev
    if is_usd:
        from app.services.market_data_service import get_usd_inr_rate

        m = m * to_decimal(get_usd_inr_rate())
    return quantize_money(m)


def intraday_margin(
    s: dict,
    *,
    qty: Decimal,
    mark: Decimal,
    lot_size: int,
    strike: Decimal = ZERO,
    is_short_option: bool = False,
    is_usd: bool = False,
) -> Decimal:
    """What it costs to hold `qty` INTRADAY, priced at the current market.

    The morning half of `overnight_margin`: `s` is resolved with
    product_type="MIS", so the product-aware fields (`leverage`,
    `margin_percentage`, `fixed_margin_per_lot`, `strike_margin_rate`) carry the
    intraday tier. Mirrors `order_validator`'s margin block, which is what a
    fresh MIS order on the same contract would lock - strike-based margin
    applies to WRITTEN options only, as it does there.
    """
    mode = s.get("margin_calc_mode") or "times"
    fixed = to_decimal(s.get("fixed_margin_per_lot") or 0)
    rate = to_decimal(s.get("strike_margin_rate") or 0)

    if mode == "fixed" and fixed > 0:
        return quantize_money(fixed * (qty / to_decimal(max(1, lot_size))))

    if mode == "strike_pct" and is_short_option and strike > 0 and rate > 0:
        return quantize_money(qty * strike * rate)

    pct = to_decimal(s.get("margin_percentage") or 100.0) / to_decimal(100)
    lev = to_decimal(s.get("leverage") or 1.0) or to_decimal(1)
    m = qty * mark * pct / lev
    if is_usd and mode != "strike_pct":
        from app.services.market_data_service import get_usd_inr_rate

        m = m * to_decimal(get_usd_inr_rate())
    return quantize_money(m)


async def _segment_float(user_id, kind: str):
    """This wallet's floating P&L, through the platform's own helper.

    Not a private re-implementation: `order_validator`, `block_margin` and the
    AVAILABLE tile all read it from `segment_wallet_service.segment_float_pnl`,
    and the carry has to agree with them or it sizes against a balance the user
    never sees. Returns 0 for the MAIN wallet, which has no segment float, and
    on any error - a P&L that will not resolve must not become a reason to
    square somebody off.
    """
    try:
        from app.services import segment_wallet_service, wallet_kinds

        if not wallet_kinds.is_segment_kind(kind):
            return ZERO
        return await segment_wallet_service.segment_float_pnl(user_id, kind)
    except Exception:  # noqa: BLE001
        import logging as _lg3

        _lg3.getLogger(__name__).warning(
            "carry_float_pnl_failed user=%s kind=%s", user_id, kind, exc_info=True
        )
        return ZERO


def _exit_action(pos):
    """The order that CLOSES this position: a long is sold, a short is bought.

    Which decides the side of the book it meets - a long exits into the BID, a
    short lifts the ASK - and that is the price both the carry margin and the
    carry square-off are measured at.
    """
    from app.models._base import OrderAction as _OA

    return _OA.SELL if pos.quantity > 0 else _OA.BUY


async def _exit_price(token: str, action, fallback: Decimal) -> Decimal:
    """The price this square-off would actually fill at: a BUY takes the ask,
    a SELL hits the bid.

    Same rule `matching_engine` applies to every ordinary order - it is
    restated here only because the rollover has to FORCE a price (the live feed
    is often already dead by the time the carry sweep runs, and the engine's
    zero-price guard would otherwise leave the position stuck MIS overnight).
    Forcing the LTP instead, as it used to, filled a trim at a price that was on
    neither side of the book.

    Falls back to the caller's mark whenever the book is missing or crossed -
    an inverted quote points both sides the wrong way, so it is not usable.
    """
    try:
        from app.models._base import OrderAction as _OA
        from app.services import market_data_service as _mds
        from app.services.matching_engine import is_crossed_quote

        q = await _mds.get_quote(token)
        bid = to_decimal(q.get("bid") or 0)
        ask = to_decimal(q.get("ask") or 0)
        if bid > 0 and ask > 0 and not is_crossed_quote(bid, ask):
            return ask if action == _OA.BUY else bid
    except Exception:  # noqa: BLE001 - never let a quote miss block the carry
        pass
    return fallback


async def _force_square_whole(pos, close_reason: str) -> bool:
    """Close a position outright at the exit-side price. True when it closed.

    The wallet is the authority at rollover. A leg whose carry margin cannot be
    blocked must be SQUARED, never left in MIS — MIS overnight is the one
    outcome that is neither carried nor closed, and it holds the position at
    INTRADAY leverage, half the margin it needs, until somebody notices.

    Live, 2026-09-09 MCX: LEAD26SEPFUT needed 50,043.75 more to reach its 50x
    carry margin, both passes failed, and it sat open all night on 50,298.75
    instead of 1,00,342.50.

    Forces a price for the same reason the trim path does: this runs at or
    after the close, when the live LTP has gone to 0 and the engine's
    zero-price block would leave the position stuck exactly as it is.
    """
    import logging as _lg

    from app.models._base import OrderType as _OT
    from app.models.user import User as _User
    from app.services import market_data_service as _mds, order_service

    _log = _lg.getLogger(__name__)
    try:
        user_doc = await _User.get(pos.user_id)
        if user_doc is None:
            return False
        lot_size = max(1, int(pos.instrument.lot_size or 1))
        qty_abs = abs(to_decimal(pos.quantity))
        if qty_abs <= 0:
            return False
        action = _exit_action(pos)
        try:
            _ltp = to_decimal(await _mds.get_ltp(pos.instrument.token))
        except Exception:  # noqa: BLE001
            _ltp = to_decimal(0)
        if _ltp <= 0:
            _ltp = to_decimal(getattr(pos, "ltp", None) or 0)
        if _ltp <= 0:
            _ltp = to_decimal(pos.avg_price)
        px = await _exit_price(pos.instrument.token, action, _ltp)

        await order_service.place_order(
            user=user_doc,
            payload={
                "token": pos.instrument.token,
                "action": action.value,
                "order_type": _OT.MARKET.value,
                "product_type": pos.product_type.value,
                "lots": max(0.01, float(qty_abs) / lot_size),
                "force_quantity": float(qty_abs),
                "is_squareoff": True,
                "force_fill_price": float(px) if px > 0 else None,
                "placed_from": "INTRADAY_ROLLOVER",
                "close_reason": close_reason,
            },
        )
        closed = await Position.get(pos.id)
        if closed is not None and closed.status == PositionStatus.CLOSED:
            if not closed.close_reason:
                closed.close_reason = close_reason
                await closed.save()
            return True
        return False
    except Exception:  # noqa: BLE001 — reported by the caller
        _log.warning(
            "carry_force_square_failed pos=%s sym=%s user=%s",
            pos.id, pos.instrument.symbol, pos.user_id, exc_info=True,
        )
        return False


async def _fifo_carry_plan(rows: list, strikes: dict | None = None) -> dict:
    """PORTFOLIO-level FIFO partial-carry planner (operator spec, 2026-08-31).

    Decides, per (user, wallet-kind), HOW MUCH of each open position may carry
    overnight when the wallet can't back the FULL overnight margin of every
    position at once. Returns ``{position_id: target_carriable_qty}`` (absolute
    qty). ``convert_intraday_to_carry`` then squares ``open_qty − carriable``
    and rolls the remainder to NRML.

    Model (confirmed with operator):
      • available   = wallet cash balance (available_balance + used_margin)
                      + net floating P&L of ALL open positions in that wallet.
                      Credit limit is NOT counted.
      • need        = Σ overnight_margin(position)  over the wallet's positions.
      • If need ≤ available → EVERYTHING carries (target = full qty).
      • Else square OLDEST-first (by opened_at ASC — first-in, first-squared),
        releasing each whole position's overnight margin, until the cumulative
        released ≥ (need − available). The BOUNDARY position squares only the
        fraction needed to close the gap; every NEWER position carries in full.

    Worked example (operator): 5 MCX positions @ ₹1cr each, overnight leverage
    Silver 25× Copper 22× Crude 20× Zinc 18× Gold 40× → need 21.59L, wallet 5L
    → square Silver+Copper+Crude whole (13.54L) + 13,180 Zinc (3.05L) = 16.59L;
    carry 10,800 Zinc + 64.51 Gold. A −1L close-P&L squares ~4,316 Zinc MORE;
    a +2L close-P&L squares ~8,600 Zinc LESS — because P&L moves `available`.

    Only positions that actually carry overnight are grouped:
    ``selling_overnight=false`` rows are excluded here (the caller hard-closes
    them regardless), so their margin never distorts the portfolio total.
    """
    from collections import defaultdict as _dd

    from app.services import netting_service, wallet_router
    from app.services.market_data_service import (
        get_ltp as _get_ltp,
        is_usd_quoted_segment as _is_usd,
    )
    from app.services.wallet_kinds import wallet_kind_for_segment as _kind_of

    # (user_id, wallet_kind) → list of per-position records.
    groups: dict = _dd(list)
    if strikes is None:
        strikes = await _strikes_for(rows)

    for pos in rows:
        try:
            _otype = _opt_type_of(pos.instrument.symbol)
            resolved = await netting_service.get_effective_settings(
                pos.user_id,
                pos.instrument.segment,
                action="BUY" if pos.quantity >= 0 else "SELL",
                option_type=_otype,
                product_type="NRML",
                symbol=pos.instrument.symbol,
            )
        except Exception:  # noqa: BLE001 — a resolver miss just omits this pos
            continue
        s = resolved.get("settings") or {}
        if not bool(s.get("selling_overnight", True)):
            continue  # hard-closed by caller; keep it out of the portfolio total

        # A contract expiring TODAY does not survive the night either: it is
        # settled by `expiry_cleanup` once its segment closes, at the proper
        # price (intrinsic value for options). Counting its overnight margin in
        # the portfolio total would reserve budget for something that is about
        # to be settled anyway — and, worse, could square a perfectly healthy
        # position to make room for it. Left out of `need` entirely; the
        # settlement path handles it. Deliberately NOT squared here: doing that
        # at market would rob an option of its intrinsic settlement.
        try:
            from app.services.instrument_service import effective_expiry as _eff_exp
            from app.utils.time_utils import now_ist as _now_ist

            _exp = _eff_exp(pos.instrument)
            if _exp is not None and _exp <= _now_ist().date():
                continue
        except Exception:  # noqa: BLE001 — no expiry data, treat as a live contract
            pass

        cur_avg = to_decimal(pos.avg_price)
        cur_qty_abs = to_decimal(abs(pos.quantity))
        if cur_qty_abs <= 0:
            continue

        _is_usd_seg = _is_usd(pos.segment_type) or _is_usd(pos.instrument.segment)
        lot_size = max(1, int(pos.instrument.lot_size or 1))

        # Overnight (carry) margin at the price this position would EXIT at -
        # bid for a long, ask for a short (operator rule 2: "margin to be
        # calculated, qty multiply to current bid/ask"). Same basis the main
        # loop re-locks against, so the plan and the executor agree. LTP is only
        # the fallback for when there is no book, which at the close is often.
        try:
            _ltp = to_decimal(await _get_ltp(pos.instrument.token))
        except Exception:  # noqa: BLE001
            _ltp = to_decimal(0)
        if _ltp <= 0:
            _ltp = to_decimal(getattr(pos, "ltp", None) or 0)
        if _ltp <= 0:
            _ltp = cur_avg
        _mark = await _exit_price(pos.instrument.token, _exit_action(pos), _ltp)

        ovn_margin = overnight_margin(
            s,
            qty=cur_qty_abs,
            mark=_mark,
            lot_size=lot_size,
            strike=strikes.get(str(pos.instrument.token), ZERO),
            is_usd=_is_usd_seg,
        )

        # Smallest carriable step (whole contract for NSE/MCX; fine step for
        # fractional crypto/forex) — mirrors the main loop's qty_step.
        step_lot = to_decimal(s.get("min_lot") or 1) or to_decimal(1)
        _lot_step = step_lot * to_decimal(lot_size)
        qty_step = _lot_step if _lot_step < to_decimal(1) else to_decimal(1)

        # What squaring this leg COSTS. Freeing a position's margin is not
        # free: the close books brokerage, and that money leaves the same
        # wallet the carry is being funded from. Counted here so the plan
        # cannot spend it twice — see the `released` accounting below.
        try:
            from app.services.brokerage_calculator import _brokerage_from_netting

            sq_charge = _brokerage_from_netting(
                s, qty=float(cur_qty_abs), price=_mark, lot_size=lot_size
            )
        except Exception:  # noqa: BLE001 — a charge we cannot price is not a
            sq_charge = ZERO  # reason to skip the leg; it just costs nothing here

        groups[(pos.user_id, _kind_of(pos.segment_type))].append(
            {
                "pos": pos,
                "qty": cur_qty_abs,
                "ovn_margin": ovn_margin,
                "sq_charge": sq_charge,
                "qty_step": qty_step,
                "opened_at": getattr(pos, "opened_at", None) or getattr(pos, "created_at", None),
            }
        )

    plan: dict = {}
    for (user_id, _kind), recs in groups.items():
        try:
            wallet = await wallet_router.get(user_id, _kind)
            # The carry budget is the WALLET BALANCE AS THE OPERATOR READS IT,
            # which is the figure on the screen - and that figure already has
            # floating P&L in it. Everything else on the platform agrees:
            #
            #   order_validator   available += segment_float_pnl(...)
            #   block_margin      cash_needed = margin - float_pnl
            #   AVAILABLE tile    avail + credit_limit + float_pnl
            #
            # Taking it out (2026-09-07, on a reading of "cf should be only
            # according to wallet balance" that meant the STORED field) left the
            # planner alone in disagreeing with all of them, and it over-squared
            # by exactly the floating profit. On the live book: the screen said
            # 8,05,002.58, the stored cash was 4,96,768.34, and the sweep closed
            # BANKNIFTY26SEPFUT whole and cut NIFTY26SEPFUT 313.95 -> 63 while
            # leaving 3,02,393 of that balance unused.
            #
            # Credit limit stays OUT, as it always has been - that is a separate
            # facility, and no one has asked for it to back an overnight carry.
            available = to_decimal(wallet.available_balance) + to_decimal(
                wallet.used_margin
            )
            available += await _segment_float(user_id, _kind)
        except Exception:  # noqa: BLE001
            available = to_decimal(0)
        need = sum((r["ovn_margin"] for r in recs), to_decimal(0))

        if need <= available:
            for r in recs:  # whole portfolio fits → carry everything
                plan[r["pos"].id] = r["qty"]
            continue

        shortfall = need - available
        # FIFO: first-in first-squared. `datetime.min` keeps a null-timestamp
        # row deterministically oldest rather than crashing the sort.
        from datetime import datetime as _dtc

        recs.sort(key=lambda r: r["opened_at"] or _dtc.min)
        released = to_decimal(0)
        for r in recs:
            if released >= shortfall:
                plan[r["pos"].id] = r["qty"]  # gap already closed → carry full
                continue
            gap = shortfall - released
            m = r["ovn_margin"]
            # A square frees its overnight margin but PAYS its brokerage out of
            # the same wallet, so the net progress towards the gap is the
            # difference. Counting the margin alone is what let a plan land
            # exactly on the line and then come up short by the charges: on
            # 2026-09-09 the five MCX trims booked 84.51 of brokerage the plan
            # had already spent.
            net = m - r.get("sq_charge", ZERO)
            if net < 0:
                net = to_decimal(0)
            if net <= gap or m <= 0:
                plan[r["pos"].id] = to_decimal(0)  # square this whole position
                released += net
                continue
            # Boundary position: carry the fraction whose margin is NOT needed.
            # Sized against `net`, so the part squared covers the gap AFTER its
            # own brokerage rather than before it.
            frac_carry = (net - gap) / net if net > 0 else to_decimal(0)
            step = r["qty_step"] if r["qty_step"] > 0 else to_decimal(1)
            raw_carry = r["qty"] * frac_carry
            steps = int(raw_carry / step)
            carriable = quantize_money(to_decimal(steps) * step)
            if carriable > r["qty"]:
                carriable = r["qty"]
            if carriable < 0:
                carriable = to_decimal(0)
            plan[r["pos"].id] = carriable
            released += (r["qty"] - carriable) / r["qty"] * net if r["qty"] > 0 else net
    return plan


async def convert_intraday_to_carry(segment_set: frozenset[str] | set[str]) -> dict[str, int]:
    """At market close for a segment group, flip every open MIS position in
    that group to NRML. For each position we re-resolve the NRML margin
    against the user's effective segment settings; if the wallet can't
    afford the overnight delta, the position is force-squareoff'd before
    the type flip (so we never leave it in NRML while under-margined).

    Also sweeps already-open NRML positions in the group: any whose wallet
    can't cover the (correctly-resolved) carry margin is force-closed too.
    This catches carry positions that slipped through under-funded earlier
    (e.g. the option_type=None margin bug) and flattens them at the next EOD.
    Affordable NRML positions are left untouched.

    Returns a small summary dict for logging / audit:
        {"converted": N, "force_closed": M, "skipped": K}

    Used by the `intraday_to_carry_loop` lifespan task. The loop calls this
    once per IST day per segment group, right after the exchange's close
    minute.
    """
    import logging as _lg

    from app.core.redis_client import cache_delete_pattern
    from app.models._base import ProductType as _PT
    from app.models.audit_log import AuditAction
    from app.services import (
        audit_service,
        netting_service,
        order_service,
        wallet_router,
        wallet_service,
    )
    from app.services.market_data_service import is_usd_quoted_segment
    from app.services.wallet_kinds import wallet_kind_for_segment

    _clog = _lg.getLogger(__name__)

    if not segment_set:
        return {"converted": 0, "force_closed": 0, "skipped": 0}

    # Fetch BOTH MIS and NRML positions in this segment group. MIS rows
    # get the normal rollover treatment; NRML rows are only touched when
    # admin has set `allowOvernight=false` on the segment, in which case
    # we force-close them too (the segment-spec says nothing can carry
    # past close).
    rows = await Position.find(
        {
            "status": PositionStatus.OPEN.value,
            "product_type": {"$in": [_PT.MIS.value, _PT.NRML.value]},
            "instrument.segment": {"$in": list(segment_set)},
        }
    ).to_list()

    # Snapshot each affected user's settlement_outstanding BEFORE closing
    # anything, so the post-batch close-ordering correction nets only the
    # phantom this rollover books — not pre-existing / genuine shortfall.
    phantom_before: dict = {}
    for _uid in {p.user_id for p in rows}:
        try:
            _w0 = await wallet_service.get_or_create(_uid)
            phantom_before[_uid] = to_decimal(_w0.settlement_outstanding)
        except Exception:  # noqa: BLE001
            pass

    # Portfolio-level FIFO carry plan (operator spec): {position_id →
    # target_carriable_qty}. When a wallet can't back the FULL overnight margin
    # of every open position, the plan squares OLDEST-first (first-in first-
    # squared) and partials only the boundary position; newer positions carry
    # whole. The loop below honours this per-position target instead of the old
    # per-position proportional shrink. A planner failure falls back to the
    # legacy per-position affordability math so a rollover never wedges.
    # Strikes for the option legs, once for the whole sweep - the planner and
    # the executor below both price written options on the strike notional.
    _strike_by_token = await _strikes_for(rows)
    try:
        _carry_plan = await _fifo_carry_plan(rows, _strike_by_token)
    except Exception:  # noqa: BLE001
        _carry_plan = {}

    converted = 0
    force_closed = 0
    skipped = 0
    #: Positions whose MIS->NRML flip could not block its margin on the first
    #: pass. Retried after the loop, when the squares and releases have freed
    #: theirs. See the failure handler below for why the order matters.
    _deferred: list = []

    for pos in rows:
        # Resolve NRML-side margin via the same resolver that runs at
        # order-placement time. Single source of truth — admin's segment
        # override stack is honoured.
        try:
            # Derive CE/PE from the symbol (the Position's InstrumentRef
            # snapshot has no option_type field) so the resolver applies the
            # admin's per-side option overrides (e.g. Opt Sell Mode=Fixed,
            # Opt Sell Overnight=🪙15000) instead of silently falling back to
            # the generic segment Times/% margin. Without this the carry
            # margin is massively UNDER-computed (~20% of notional vs the
            # configured 🪙15000/lot), so `delta` looks affordable and an
            # under-funded option position is NEVER force-closed at EOD —
            # it rolls into NRML uncovered. Mirrors the positions endpoint.
            _otype = _opt_type_of(pos.instrument.symbol)
            resolved = await netting_service.get_effective_settings(
                pos.user_id,
                pos.instrument.segment,
                action="BUY" if pos.quantity >= 0 else "SELL",
                option_type=_otype,
                product_type="NRML",
                symbol=pos.instrument.symbol,
            )
        except Exception:  # noqa: BLE001
            _clog.warning(
                "carry_settings_resolve_failed pos=%s sym=%s user=%s",
                pos.id, pos.instrument.symbol, pos.user_id, exc_info=True,
            )
            skipped += 1
            continue
        s = resolved.get("settings") or {}

        # Hard close-out path: admin disabled overnight carrying for this
        # segment (`allowOvernight=false`). Nothing carries past close —
        # squareoff every open position regardless of product type. Runs
        # before the type-flip / margin-recompute below so we don't bother
        # locking new margin on a position we're about to close.
        allow_overnight = bool(s.get("selling_overnight", True))
        if not allow_overnight:
            from app.models._base import OrderAction as _OA, OrderType as _OT
            from app.models.user import User as _User

            try:
                user_doc = await _User.get(pos.user_id)
                if user_doc is None:
                    _clog.warning(
                        "carry_user_missing pos=%s sym=%s user=%s branch=no_overnight",
                        pos.id, pos.instrument.symbol, pos.user_id,
                    )
                    skipped += 1
                    continue
                qty_open = abs(pos.quantity)
                lots_open = max(0.01, qty_open / max(1, pos.instrument.lot_size or 1))
                action = _OA.SELL if pos.quantity > 0 else _OA.BUY
                await order_service.place_order(
                    user=user_doc,
                    payload={
                        "token": pos.instrument.token,
                        "action": action.value,
                        "order_type": _OT.MARKET.value,
                        "product_type": pos.product_type.value,
                        "lots": lots_open,
                        "force_quantity": qty_open,
                        "is_squareoff": True,
                        "placed_from": "OVERNIGHT_DISABLED_CLOSE",
                    },
                )
                # Stamp a specific close_reason so the user sees WHY the
                # position closed.  "EOD_OVERNIGHT_DISABLED" — segment
                # doesn't allow carry-forward at all (intraday-only
                # product).  More informative than the legacy "AUTO".
                try:
                    refreshed = await Position.get(pos.id)
                    if refreshed and refreshed.status == PositionStatus.CLOSED and not refreshed.close_reason:
                        refreshed.close_reason = "EOD_OVERNIGHT_DISABLED"
                        await refreshed.save()
                except Exception:  # noqa: BLE001
                    pass
                force_closed += 1
            except Exception:  # noqa: BLE001
                _clog.warning(
                    "carry_no_overnight_close_failed pos=%s sym=%s",
                    pos.id, pos.instrument.symbol, exc_info=True,
                )
                skipped += 1
            continue

        # `allowOvernight=true`: compute the overnight requirement for BOTH
        # MIS and already-open NRML positions. A MIS position converts to NRML
        # when affordable; ANY position (MIS or NRML) whose wallet can't cover
        # the carry is force-closed in the branch below. Extending the check to
        # NRML squares off under-funded carry positions that slipped through
        # earlier (e.g. the option_type=None margin bug let them roll in
        # uncovered) at the next EOD instead of leaving them stuck open. An
        # already-NRML position that IS affordable is left exactly as-is (no
        # type flip, no re-lock) — see the MIS-only gate before the flip.

        # Compute the overnight margin requirement against the same
        # notional that's currently locked. Mirrors order_validator's
        # fixed-mode vs percent-vs-times logic — BUT we read the
        # `overnight_*` triple, not the product-aware `leverage` /
        # `margin_percentage` / `fixed_margin_per_lot`. In Times mode the
        # resolver deliberately keeps those product-aware fields on the
        # INTRADAY value (the "symmetric-Times patch"), so reading them
        # here returned 500× for an MCX FUT row whose admin had set
        # 500× intraday / 70× overnight — and the loop computed
        # delta=0 and silently skipped force-close. Reading the
        # explicit overnight fields gives the rollover the right
        # requirement so a wallet that can't cover the carry actually
        # triggers the force-squareoff branch below.
        cur_avg = to_decimal(pos.avg_price)
        cur_qty_abs = to_decimal(abs(pos.quantity))
        lot_size = max(1, int(pos.instrument.lot_size or 1))
        _is_usd_pos = is_usd_quoted_segment(pos.segment_type) or is_usd_quoted_segment(
            pos.instrument.segment
        )

        # The live mark, resolved BEFORE the margin because the margin is priced
        # at it. The carry runs at MARKET CLOSE - the exact moment the feed can
        # be down, so get_ltp returns 0. Fall back to the position's LAST stored
        # mark (`pos.ltp`, refreshed by the risk enforcer on every tick), and to
        # its avg price only as a last resort. This whole chain is itself just
        # the fallback: `_exit_price` below prefers the live book.
        try:
            from app.services import market_data_service as _mds0

            _ltp_now = to_decimal(await _mds0.get_ltp(pos.instrument.token))
        except Exception:  # noqa: BLE001
            _ltp_now = to_decimal(0)
        if _ltp_now <= 0:
            _ltp_now = to_decimal(getattr(pos, "ltp", None) or 0)
        if _ltp_now <= 0:
            _ltp_now = cur_avg

        # Priced at the EXIT side of the book - bid for a long, ask for a short
        # (operator rule 2) - which is the same mark the FIFO planner sized the
        # trim against. This used to read `cur_avg`, the ENTRY price, so the plan
        # and the re-lock disagreed by however far the instrument had moved since
        # the fill, and the operator saw tonight's requirement computed off a
        # price from hours ago.
        _mark = await _exit_price(pos.instrument.token, _exit_action(pos), _ltp_now)
        new_margin = overnight_margin(
            s,
            qty=cur_qty_abs,
            mark=_mark,
            lot_size=lot_size,
            strike=_strike_by_token.get(str(pos.instrument.token), ZERO),
            is_usd=_is_usd_pos,
        )
        old_margin = to_decimal(pos.margin_used)
        delta = new_margin - old_margin

        # Floating P&L is deliberately NOT part of the carry budget any more.
        # It used to be, on an earlier instruction that a 20k profit lifted a 1L
        # carry budget to 1.2L. Operator rule 3 has taken it out: what carries is
        # decided by the wallet balance alone.

        wallet = await wallet_router.get(pos.user_id, pos.segment_type)

        # Portfolio-FIFO target for THIS position (absolute carriable qty).
        # None → not planned (planner skipped/failed) → fall back to the legacy
        # per-position affordability. A target ≥ open qty means "carry whole";
        # a target < open qty (incl. 0) means "square down to the target".
        _target = _carry_plan.get(pos.id)
        if _target is not None:
            _needs_trim = to_decimal(_target) < cur_qty_abs
            affordable = not _needs_trim
        else:
            _needs_trim = None
            # Same budget the planner uses, floating P&L included - a planner
            # failure must not silently change how much gets squared.
            affordable = (
                to_decimal(wallet.available_balance)
                + await _segment_float(pos.user_id, wallet_kind_for_segment(pos.segment_type))
            ) >= delta

        _do_partial = (
            _needs_trim if _needs_trim is not None else (delta > 0 and not affordable)
        )
        if _do_partial:
            # ── PARTIAL CARRY ────────────────────────────────────────────
            # Can't cover the overnight margin for the WHOLE position → carry
            # only as much as the wallet backs and square off ONLY the excess
            # (operator spec). Funds available to back the carry:
            #   free balance + THIS position's locked margin (frees as we
            #   reduce). Wallet balance, nothing else.
            # Overnight margin is LINEAR in quantity, so:
            #   carriable_qty = floor_to_lot( qty × funds ÷ full_carry_margin )
            # Floor to whole lots (safe — the carried part is always covered).
            # If it can't cover even 1 lot → square the WHOLE position.
            from app.models._base import OrderAction as _OA, OrderType as _OT
            from app.models.user import User as _User

            try:
                user_doc = await _User.get(pos.user_id)
                if user_doc is None:
                    _clog.warning(
                        "carry_user_missing pos=%s sym=%s user=%s branch=partial",
                        pos.id, pos.instrument.symbol, pos.user_id,
                    )
                    skipped += 1
                    continue
                lot_size = max(1, int(pos.instrument.lot_size or 1))
                # Free balance, THIS position's own locked margin (which frees
                # as it is reduced), and the wallet's floating P&L - the same
                # three the planner and the order validator count. No credit
                # limit, same as the planner.
                funds = (
                    to_decimal(wallet.available_balance)
                    + old_margin
                    + await _segment_float(
                        pos.user_id, wallet_kind_for_segment(pos.segment_type)
                    )
                )

                # Smallest QTY we may carry. Operator rule: carry EXACTLY what the
                # wallet funds back and square only the true excess — do NOT floor
                # to whole lots (that force-closed an affordable remainder, e.g. a
                # 1-lot MCX position whose money covered 2,020 of 2,500 got squared
                # WHOLE just because it couldn't make a full lot). For fractional-
                # lot instruments (crypto/forex, min_lot < 1) keep their fine step;
                # for whole-lot instruments (NSE/MCX) drop to a single contract so
                # the carried qty follows the money, not the lot boundary.
                step_lot = to_decimal(s.get("min_lot") or 1)
                if step_lot <= 0:
                    step_lot = to_decimal(1)
                _lot_qty_step = step_lot * to_decimal(lot_size)
                qty_step = _lot_qty_step if _lot_qty_step < to_decimal(1) else to_decimal(1)
                min_qty = qty_step

                # ── Operator free-margin sizing (dabba/CFD) ──────────────────
                # Size the carriable qty against the OVERNIGHT margin computed at
                # the LIVE close price (LTP), NOT the entry avg, and do NOT add
                # floating profit to the denominator. The segment wallet already
                # counts live floating P&L as buying power in
                # `segment_wallet_service.block_margin` (cash_needed = margin −
                # float_pnl), so the carried part's own float backs its re-lock —
                # the old "+ floating_profit" denominator double-counted that and
                # under-carried profitable positions. This makes the three
                # operator scenarios hold exactly:
                #
                #     carriable_qty = free_funds × overnight_leverage ÷ LTP
                #
                # where free_funds = available + freed intraday margin + float P&L
                # + credit (the `funds` numerator below). A floating LOSS shrinks
                # `funds`; a floating PROFIT grows it — symmetric, and identical to
                # what the order-panel "Avl margin" already shows the user.
                carriable_qty = to_decimal(0)
                # Same figure as `new_margin` above, by construction - this is
                # the fallback sizing used only when the portfolio planner is
                # absent, and it must not drift from the planner again.
                _carry_denom = new_margin
                if funds > 0 and _carry_denom > 0:
                    # Exact money-backed qty, floored ONLY to the minimum tradeable
                    # step (qty_step) — no whole-lot haircut. So a position whose
                    # funds cover 2,020 of a 2,500 lot carries 2,020 and squares 480.
                    raw_carry_qty = cur_qty_abs * funds / _carry_denom
                    steps = int(raw_carry_qty / qty_step)
                    carriable_qty = quantize_money(to_decimal(steps) * qty_step)
                    if carriable_qty > cur_qty_abs:
                        carriable_qty = cur_qty_abs

                # Portfolio-FIFO override: the planner already sized `carriable`
                # across the WHOLE wallet (oldest-first, boundary-partial), so it
                # WINS over the per-position free-margin math above (which stays
                # the fallback when the planner is absent). target 0 → whole square.
                if _target is not None:
                    carriable_qty = to_decimal(_target)
                    if carriable_qty > cur_qty_abs:
                        carriable_qty = cur_qty_abs
                    if carriable_qty < 0:
                        carriable_qty = to_decimal(0)

                action = _OA.SELL if pos.quantity > 0 else _OA.BUY
                if carriable_qty < min_qty:
                    # Can't carry even the MINIMUM step → square the WHOLE.
                    # A PLANNED portfolio trim (oldest-first, wallet over-exposed)
                    # and a genuine can't-afford-even-1-step get distinct reasons
                    # so the blotter explains WHY the position closed.
                    square_qty = cur_qty_abs
                    close_reason = "CARRY_FORWARD_TRIM" if _target is not None else "CARRY_FORWARD_FAIL"
                    do_convert = False
                else:
                    square_qty = cur_qty_abs - carriable_qty
                    close_reason = "CARRY_FORWARD_PARTIAL"
                    do_convert = True

                # 1) Square the excess (or whole) at market.
                if square_qty > 0:
                    # Already resolved above for the margin, and `action` is
                    # `_exit_action(pos)` by construction - the same side.
                    _exit_px = _mark
                    lots_sq = max(0.01, float(square_qty) / lot_size)
                    await order_service.place_order(
                        user=user_doc,
                        payload={
                            "token": pos.instrument.token,
                            "action": action.value,
                            "order_type": _OT.MARKET.value,
                            "product_type": pos.product_type.value,
                            "lots": lots_sq,
                            "force_quantity": float(square_qty),
                            "is_squareoff": True,
                            # Fill on the side this position actually EXITS on -
                            # a long sells into the bid, a short buys from the ask
                            # - which is the rule `matching_engine` already applies
                            # to every ordinary square-off. The rollover was
                            # forcing the LTP instead, so a carry trim filled at a
                            # price nobody was quoting (operator: gold squared at
                            # 152815 when the book was 152666 / 152818).
                            #
                            # It still has to FORCE a price rather than let the
                            # engine look one up: the carry runs at/after the
                            # market close, when the live LTP has gone to 0 and the
                            # engine's zero-price block (STALE_FEED) would leave
                            # the position stuck MIS overnight. `_exit_px` falls
                            # back through LTP -> stored mark -> avg, so it is
                            # always a real recent price.
                            "force_fill_price": float(_exit_px) if _exit_px > 0 else None,
                            "placed_from": "INTRADAY_ROLLOVER",
                            # On the ORDER, not only the position: a partial
                            # square leaves the position open, so a reason kept
                            # there never reached the blotter and the row read
                            # "USER" (CL97486914 GOLDM, 24 Nov 23:56, 3 of 10).
                            "close_reason": close_reason,
                        },
                    )
                    # Stamp the close_reason ONLY if the position fully closed
                    # (whole-square case). On a partial reduce the position
                    # stays OPEN and rolls to NRML below.
                    try:
                        _closed = await Position.get(pos.id)
                        if _closed and _closed.status == PositionStatus.CLOSED and not _closed.close_reason:
                            _closed.close_reason = close_reason
                            await _closed.save()
                    except Exception:  # noqa: BLE001
                        pass
                    force_closed += 1

                # 2) Carry the REMAINING (now affordable) position → NRML.
                if do_convert:
                    refreshed = await Position.get(pos.id)
                    if (
                        refreshed
                        and refreshed.status == PositionStatus.OPEN
                        and refreshed.product_type in (_PT.MIS, _PT.NRML)
                    ):
                        red_qty_abs = to_decimal(abs(refreshed.quantity))
                        # Overnight margin scales linearly with qty.
                        red_new_margin = quantize_money(new_margin * red_qty_abs / cur_qty_abs)
                        red_old_margin = to_decimal(refreshed.margin_used)
                        red_delta = red_new_margin - red_old_margin
                        try:
                            if red_delta > 0:
                                await wallet_router.block_margin(
                                    refreshed.user_id, refreshed.segment_type, red_delta
                                )
                            elif red_delta < 0:
                                await wallet_router.release_margin(
                                    refreshed.user_id, refreshed.segment_type, -red_delta
                                )
                            refreshed.product_type = _PT.NRML
                            refreshed.margin_used = Decimal128(str(red_new_margin))
                            await refreshed.save()
                            await _recompute_tracker(
                                user_id=refreshed.user_id,
                                segment_type=refreshed.segment_type,
                                token=refreshed.instrument.token,
                            )
                            await _charge_carry_forward(refreshed, s)
                            converted += 1
                        except Exception:  # noqa: BLE001
                            _clog.warning(
                                "carry_partial_relock_failed pos=%s sym=%s need=%s",
                                pos.id, pos.instrument.symbol, red_delta, exc_info=True,
                            )
                            skipped += 1
            except Exception:  # noqa: BLE001
                _clog.warning(
                    "carry_partial_failed pos=%s sym=%s", pos.id, pos.instrument.symbol,
                    exc_info=True,
                )
                skipped += 1
            continue

        # This position IS carrying overnight (it passed the affordability
        # check above). Debit the segment's carry-forward charge (% of notional)
        # once — for BOTH a MIS→NRML conversion and an already-NRML carry.
        await _charge_carry_forward(pos, s)

        # Already NRML: re-lock up to the carry margin when it holds less.
        # Crypto / forex orders are NRML from the first fill at the INTRADAY
        # tier (order_validator's forced-NRML default), so without this they
        # sat overnight on intraday margin. Client, 14 Dec: every instrument
        # takes carry margin at the close. A position already holding at least
        # the carry keeps what it has - nothing is released at the close.
        if pos.product_type != _PT.MIS and (pos.product_type != _PT.NRML or delta <= 0):
            continue

        # Type flip + margin reconciliation.
        try:
            if delta > 0:
                await wallet_router.block_margin(pos.user_id, pos.segment_type, delta)
            elif delta < 0:
                await wallet_router.release_margin(pos.user_id, pos.segment_type, -delta)

            pos.product_type = _PT.NRML
            pos.margin_used = Decimal128(str(new_margin))
            await pos.save()

            # Tracker counters — same magnitude, different bucket.
            # Recompute (don't increment) — same drift-immunity reasoning as
            # apply_fill above. After product_type flips MIS→NRML on the
            # Position doc, _recompute_tracker reads the new state and
            # rewrites the (intraday_lots, holding_lots) split exactly.
            await _recompute_tracker(
                user_id=pos.user_id,
                segment_type=pos.segment_type,
                token=pos.instrument.token,
            )

            try:
                await audit_service.log_event(
                    action=AuditAction.UPDATE,
                    entity_type="Position",
                    entity_id=pos.id,
                    actor_id=None,
                    target_user_id=pos.user_id,
                    metadata={
                        "kind": "INTRADAY_TO_CARRY_CONVERSION",
                        "symbol": pos.instrument.symbol,
                        "old_margin": str(old_margin),
                        "new_margin": str(new_margin),
                        "delta": str(delta),
                    },
                )
            except Exception:  # noqa: BLE001
                pass

            converted += 1
        except Exception:  # noqa: BLE001
            # The position was affordable and should simply have flipped to
            # NRML. Failing here is what leaves a leg in MIS overnight.
            #
            # Almost always an ORDERING problem rather than a real shortage.
            # The sweep walks positions one at a time: the legs that RELEASE
            # margin (squared, or converting to a smaller requirement) may come
            # after the one that needs to BLOCK more, so free cash is
            # momentarily short even though the portfolio as a whole fits - the
            # planner has already checked that it does. Live, 2026-09-07 MCX:
            #
            #   CRUDEOIL26SEP8800PE  have 1,75,416.15  need 1,84,823.60
            #   CRUDEOIL26SEPFUT     have    33,064.99  need    61,567.00
            #
            # Both were left in MIS overnight. Deferred to a second pass below,
            # once every square and release in this sweep has given its margin
            # back.
            _clog.warning(
                "carry_convert_failed pos=%s sym=%s user=%s",
                pos.id, pos.instrument.symbol, pos.user_id, exc_info=True,
            )
            _deferred.append((pos, new_margin, delta))

    # ── Second pass: the flips that ran out of free cash first time ───
    # By now every square-off and every release in this sweep has returned its
    # margin, so a leg the planner said could carry usually can. One retry, not
    # a loop: if it STILL cannot, the money genuinely is not there, and the leg
    # is SQUARED rather than left in MIS.
    #
    # Leaving it in MIS is what this used to do, and it is the one outcome that
    # is neither carried nor closed: the position stays open all night on the
    # INTRADAY margin, which for MCX futures is half what the carry needs.
    # Live, 2026-09-09: LEAD26SEPFUT needed 50,043.75 more to reach 50x, both
    # passes failed, and it sat open overnight on 50,298.75 instead of
    # 1,00,342.50. The wallet is the authority here, not the plan.
    for pos, new_margin, delta in _deferred:
        try:
            refreshed = await Position.get(pos.id)
            if (
                refreshed is None
                or refreshed.status != PositionStatus.OPEN
                or refreshed.product_type not in (_PT.MIS, _PT.NRML)
                or (refreshed.product_type != _PT.MIS
                    and to_decimal(refreshed.margin_used) >= new_margin)
            ):
                continue
            if delta > 0:
                await wallet_router.block_margin(refreshed.user_id, refreshed.segment_type, delta)
            elif delta < 0:
                await wallet_router.release_margin(refreshed.user_id, refreshed.segment_type, -delta)
            refreshed.product_type = _PT.NRML
            refreshed.margin_used = Decimal128(str(new_margin))
            await refreshed.save()
            await _recompute_tracker(
                user_id=refreshed.user_id,
                segment_type=refreshed.segment_type,
                token=refreshed.instrument.token,
            )
            converted += 1
            _clog.info(
                "carry_convert_retry_ok pos=%s sym=%s user=%s",
                refreshed.id, refreshed.instrument.symbol, refreshed.user_id,
            )
        except Exception:  # noqa: BLE001
            _clog.warning(
                "carry_convert_retry_failed pos=%s sym=%s user=%s need=%s",
                pos.id, pos.instrument.symbol, pos.user_id, delta, exc_info=True,
            )
            if await _force_square_whole(pos, "CARRY_FORWARD_FAIL"):
                force_closed += 1
                _clog.info(
                    "carry_unfunded_squared pos=%s sym=%s user=%s need=%s",
                    pos.id, pos.instrument.symbol, pos.user_id, delta,
                )
            else:
                # Could not fund the carry AND could not square it. The leg is
                # still MIS, which is the state this whole branch exists to
                # prevent — name it, because the post-sweep check downstream
                # only counts.
                _clog.warning(
                    "carry_unfunded_square_failed pos=%s sym=%s user=%s need=%s",
                    pos.id, pos.instrument.symbol, pos.user_id, delta,
                )
                skipped += 1

    # Per-user effective-settings cache no longer matches reality (the
    # product_type changed); wipe so the next read re-resolves.
    try:
        await cache_delete_pattern("netting_eff:*")
    except Exception:  # noqa: BLE001
        pass

    # Close-ordering correction: net any phantom settlement the force-close
    # branches above booked while a sibling position's margin was still
    # locked (same fix as the risk_enforcer stop-out path). Self-correcting
    # — no-op for users with no phantom; genuine capital-exhausted shortfall
    # is left intact. Only runs when something was actually force-closed.
    if force_closed and phantom_before:
        try:
            await wallet_service.net_phantom_settlement_for_users(phantom_before)
        except Exception:  # noqa: BLE001
            pass

    # Margin reconciliation — the rollover does per-position block/release DELTA
    # ops (square the excess, re-lock the carried qty at overnight margin). Those
    # deltas can drift from the truth if a step raises mid-flow or a partial
    # carry's square + re-lock don't net exactly, leaving the segment wallet's
    # used_margin out of sync with Σ(open-position margin) — the "USED MARGIN
    # tile ≠ open positions" desync an operator hit after a partial carry. Re-sync
    # every user this sweep touched to the canonical sum so any drift self-heals
    # each EOD instead of accumulating. Best-effort + idempotent (no-op when
    # already in sync); never let it fail the rollover.
    for _uid in {p.user_id for p in rows}:
        try:
            await wallet_service.recompute_used_margin(_uid)
        except Exception:  # noqa: BLE001
            _clog.warning("carry_reconcile_used_margin_failed user=%s", _uid, exc_info=True)

    # ── Nothing may still be MIS in this group ────────────────────────
    # Every path above either flips a leg to NRML or squares it, so a survivor
    # here means one of them failed silently — which is exactly how a position
    # spent a night at intraday leverage before anyone noticed. Report it by
    # name and count it, so the next sweep is not the first hint.
    try:
        _stragglers = await Position.find(
            {
                "status": PositionStatus.OPEN.value,
                "product_type": _PT.MIS.value,
                "instrument.segment": {"$in": list(segment_set)},
            }
        ).to_list()
        if _stragglers:
            _clog.error(
                "carry_left_in_mis count=%s legs=%s",
                len(_stragglers),
                [f"{p.instrument.symbol}:{p.user_id}" for p in _stragglers[:20]],
            )
    except Exception:  # noqa: BLE001 — a check must never fail the rollover
        _stragglers = []

    return {
        "converted": converted,
        "force_closed": force_closed,
        "skipped": skipped,
        "left_in_mis": len(_stragglers),
    }


async def convert_carry_to_intraday(segment_set: frozenset[str] | set[str]) -> dict[str, int]:
    """At market open for a segment group, flip every carried (NRML) position
    in that group back to MIS and re-margin it at the INTRADAY tier.

    Client, 14 Dec: "Once the client enters the trade it should be intraday. At
    the closing it should act according to carry forward margin. As soon as the
    market opens, the trades automatically convert into intraday margin."

    The close half already exists (`convert_intraday_to_carry`). Without this
    half a carried position stayed NRML for life, and because the book is
    netted (`order_service.resolve_product_type`), every lot added to it the
    next day was booked NRML at carry margin too - CL15944091 bought 5
    SILVERM27FEBFUT at 16:02 on 14 Dec and paid overnight margin on them
    because the position had carried from 10 Dec.

    Released margin goes back to the wallet. If the intraday tier is somehow
    HIGHER (price moved up overnight) the extra is blocked; when the wallet
    can't cover it the position simply stays NRML on the carry margin it
    already has - never under-margined, never squared from here.

    Left alone on purpose:
      * a contract expiring today - the expiry-day tier governs it, and the
        order validator already treats an NRML order on expiry day that way;
      * delivery-pledge positions.

    At the close the whole book goes back through `convert_intraday_to_carry`,
    so tonight's carry is re-priced and re-checked against the wallet.
    """
    import logging as _lg

    from app.core.redis_client import cache_delete_pattern
    from app.models._base import ProductType as _PT
    from app.models.audit_log import AuditAction
    from app.services import audit_service, netting_service, wallet_router, wallet_service
    from app.services.instrument_service import effective_expiry
    from app.services.market_data_service import is_usd_quoted_segment
    from app.utils.time_utils import now_ist

    _olog = _lg.getLogger(__name__)
    out = {"converted": 0, "kept_carry": 0, "skipped": 0}
    if not segment_set:
        return out

    rows = await Position.find(
        {
            "status": PositionStatus.OPEN.value,
            "product_type": _PT.NRML.value,
            "instrument.segment": {"$in": list(segment_set)},
        }
    ).to_list()
    if not rows:
        return out

    today = now_ist().date()
    _strike_by_token = await _strikes_for(rows)
    try:
        from app.models.instrument import Instrument

        _inst_by_token = {
            str(i.token): i
            for i in await Instrument.find(
                {"token": {"$in": list({p.instrument.token for p in rows})}}
            ).to_list()
        }
    except Exception:  # noqa: BLE001
        _inst_by_token = {}

    for pos in rows:
        try:
            if getattr(pos, "is_pledge", False):
                out["skipped"] += 1
                continue
            _inst = _inst_by_token.get(str(pos.instrument.token))
            _exp = effective_expiry(_inst if _inst is not None else pos.instrument)
            if _exp and _exp == today:
                out["skipped"] += 1
                continue

            _otype = _opt_type_of(pos.instrument.symbol)
            resolved = await netting_service.get_effective_settings(
                pos.user_id,
                pos.instrument.segment,
                action="BUY" if pos.quantity >= 0 else "SELL",
                option_type=_otype,
                product_type="MIS",
                symbol=pos.instrument.symbol,
            )
            s = resolved.get("settings") or {}

            qty_abs = to_decimal(abs(pos.quantity))
            lot_size = max(1, int(pos.instrument.lot_size or 1))
            try:
                from app.services import market_data_service as _mds0

                _ltp_now = to_decimal(await _mds0.get_ltp(pos.instrument.token))
            except Exception:  # noqa: BLE001
                _ltp_now = to_decimal(0)
            if _ltp_now <= 0:
                _ltp_now = to_decimal(getattr(pos, "ltp", None) or 0)
            if _ltp_now <= 0:
                _ltp_now = to_decimal(pos.avg_price)
            _mark = await _exit_price(pos.instrument.token, _exit_action(pos), _ltp_now)

            new_margin = intraday_margin(
                s,
                qty=qty_abs,
                mark=_mark,
                lot_size=lot_size,
                strike=_strike_by_token.get(str(pos.instrument.token), ZERO),
                is_short_option=bool(_otype) and pos.quantity < 0,
                is_usd=is_usd_quoted_segment(pos.segment_type)
                or is_usd_quoted_segment(pos.instrument.segment),
            )
            if new_margin <= 0:
                # A margin that resolves to nothing is a settings gap, not a
                # reason to free the whole carry.
                out["skipped"] += 1
                continue
            old_margin = to_decimal(pos.margin_used)
            delta = new_margin - old_margin

            if delta > 0:
                try:
                    await wallet_router.block_margin(pos.user_id, pos.segment_type, delta)
                except Exception:  # noqa: BLE001
                    out["kept_carry"] += 1
                    _olog.info(
                        "intraday_at_open_kept_carry pos=%s sym=%s need=%s",
                        pos.id, pos.instrument.symbol, delta,
                    )
                    continue
            elif delta < 0:
                await wallet_router.release_margin(pos.user_id, pos.segment_type, -delta)

            pos.product_type = _PT.MIS
            pos.margin_used = Decimal128(str(new_margin))
            await pos.save()
            await _recompute_tracker(
                user_id=pos.user_id,
                segment_type=pos.segment_type,
                token=pos.instrument.token,
            )
            try:
                await audit_service.log_event(
                    action=AuditAction.UPDATE,
                    entity_type="Position",
                    entity_id=pos.id,
                    actor_id=None,
                    target_user_id=pos.user_id,
                    metadata={
                        "kind": "CARRY_TO_INTRADAY_CONVERSION",
                        "symbol": pos.instrument.symbol,
                        "old_margin": str(old_margin),
                        "new_margin": str(new_margin),
                        "delta": str(delta),
                    },
                )
            except Exception:  # noqa: BLE001
                pass
            out["converted"] += 1
        except Exception:  # noqa: BLE001
            _olog.warning(
                "intraday_at_open_failed pos=%s sym=%s user=%s",
                pos.id, pos.instrument.symbol, pos.user_id, exc_info=True,
            )
            out["skipped"] += 1

    try:
        await cache_delete_pattern("netting_eff:*")
    except Exception:  # noqa: BLE001
        pass
    for _uid in {p.user_id for p in rows}:
        try:
            await wallet_service.recompute_used_margin(_uid)
        except Exception:  # noqa: BLE001
            _olog.warning("intraday_at_open_reconcile_failed user=%s", _uid, exc_info=True)
    return out


# Module-level kill switch + state — same pattern as risk_enforcer_loop.
_intraday_loop_stop = False
_last_rollover_day: dict[str, str] = {}

#: Redis mirror of the same marker. The in-process dict above is wiped by every
#: restart, so a deploy after the close made the whole carry sweep run AGAIN and
#: square off a second slice of the same book. Seen live on 2026-09-07: the NSE
#: rollover fired correctly at 15:41, a backend restart landed at ~15:45, and at
#: 15:58 it trimmed NIFTY26SEPFUT and BANKNIFTY26SEPFUT a second time.
#:
#: Redis survives the restart, so the marker does. Two days of TTL is plenty for
#: a once-a-day flag and keeps the key from lingering.
_ROLLOVER_DONE_KEY = "carry:rolled:{group}:{day}"
_ROLLOVER_DONE_TTL = 2 * 86400


async def _rollover_already_done(group: str, day_key: str) -> bool:
    """Has this group's carry sweep already run today?

    Checks the in-process dict first (free), then Redis (survives a restart).
    Fails CLOSED on a Redis error - it reports "already done" - because running
    the sweep twice squares off real positions, while skipping it once leaves
    them on intraday margin until the next run. Of the two, the second is the
    one you can recover from.
    """
    if _last_rollover_day.get(group) == day_key:
        return True
    try:
        from app.core.redis_client import get_redis

        return bool(await get_redis().get(_ROLLOVER_DONE_KEY.format(group=group, day=day_key)))
    except Exception:  # noqa: BLE001
        import logging as _lg2

        _lg2.getLogger(__name__).warning(
            "rollover_marker_read_failed group=%s", group, exc_info=True
        )
        return True


async def _mark_rollover_done(group: str, day_key: str) -> None:
    """Record it in BOTH places, so neither a restart nor a Redis blip can make
    the sweep run twice."""
    _last_rollover_day[group] = day_key
    try:
        from app.core.redis_client import get_redis

        await get_redis().set(
            _ROLLOVER_DONE_KEY.format(group=group, day=day_key), "1",
            ex=_ROLLOVER_DONE_TTL,
        )
    except Exception:  # noqa: BLE001
        import logging as _lg2

        _lg2.getLogger(__name__).warning(
            "rollover_marker_write_failed group=%s", group, exc_info=True
        )


def stop_intraday_to_carry_loop() -> None:
    global _intraday_loop_stop
    _intraday_loop_stop = True


# Minutes after the exchange close at which each group's rollover sweep fires.
# One minute is enough slack for straggler orders to settle. NSE/BSE gets a
# longer window (operator request, 2026-08-11) so a trader can still square off
# manually after the bell before the engine carries the position or force-closes
# it for want of overnight margin. Anything not listed defaults to 1.
#
# 12, not 11: NSE's closing session keeps printing past the bell — the last
# tick of 16 Sep landed at 15:41:57 — so a sweep at 15:41 books against a price
# the exchange was still moving. One more minute and Zerodha has delivered the
# session's final LTP and bid/ask. Operator: "3:42 me carry forward and
# clearing, ek min wait karna taki last sahi LTP ask bid mile."
#   NSE/BSE close 15:30 → fires 15:42
#   MCX     close 23:30 → fires 23:31
ROLLOVER_DELAY_MIN: dict[str, int] = {"INDIAN_EQUITY_FNO": 12, "MCX": 1}


def rollover_fire_after(close_t, group_name: str) -> tuple[int, int]:
    """(hour, minute) at/after which this group's rollover sweep may run.

    divmod so the delay carries into the hour — a 15:55 close + 11 min must
    become 16:06, not "15:66", which as a tuple comparison against
    `(now.hour, now.minute)` would never match and would silently skip the
    sweep for that entire day. Clamped to 23:59 for the same reason: a delay
    that would spill past midnight must still fire today rather than never.
    """
    delay_min = ROLLOVER_DELAY_MIN.get(group_name, 1)
    total = close_t.hour * 60 + close_t.minute + delay_min
    return divmod(min(total, 23 * 60 + 59), 60)


#: Market Control row -> the instrument segments it carries. CDS_* are the
#: older names forex rows were seeded under.
_INTL_CARRY_SEGMENTS: dict[str, frozenset[str]] = {
    "FOREX": frozenset({"FOREX", "CDS_FUTURE", "CDS_OPTION_BUY", "CDS_OPTION_SELL"}),
    "COMMODITIES": frozenset({"COMMODITIES"}),
    "STOCKS": frozenset({"STOCKS"}),
    "INDICES": frozenset({"INDICES"}),
}


def _in_session(now, open_t, close_t) -> bool:
    """`now` (IST) falls in [open, close). A close earlier than the open is a
    session that runs past midnight."""
    t = (now.hour, now.minute)
    o = (open_t.hour, open_t.minute)
    c = (close_t.hour, close_t.minute)
    if o < c:
        return o <= t < c
    return t >= o or t < c


async def _open_flip_once(key: str, day_key: str, segments, log) -> None:
    """Run the market-open carry -> intraday flip for `segments` once per
    `day_key`. Marked first, like the close sweep, so a restart mid-run can't
    repeat it."""
    if not segments or await _rollover_already_done(key, day_key):
        return
    await _mark_rollover_done(key, day_key)
    try:
        summary = await convert_carry_to_intraday(segments)
        log.info("carry_to_intraday_at_open", extra={"group": key, **summary})
    except Exception:  # noqa: BLE001
        log.exception("carry_to_intraday_failed group=%s", key)


async def intraday_to_carry_loop(interval_sec: float = 60.0) -> None:
    """Wake every minute; at each segment group's close minute (once per
    IST day), run `convert_intraday_to_carry` against that group.

    Segment groups + close times come from time_utils:
        • Indian equity + F&O → NSE_BSE_CLOSE (15:45 IST)
        • MCX                 → 23:55 IST
        • Forex (CDS) + crypto → no close, skipped entirely

    At each group's OPEN (NSE/BSE 09:15, MCX 09:00, or a special session's
    own open) it runs `convert_carry_to_intraday` once, so last night's carry
    goes back to intraday margin for the day.

    Weekends are skipped (Indian exchanges are closed). The per-day
    bookkeeping `_last_rollover_day` ensures we only fire once per group
    even if the loop sleeps drift slightly past the close-minute mark.
    """
    import asyncio as _asyncio
    import logging as _logging

    from app.utils.time_utils import (
        INDIAN_EQUITY_FNO_SEGMENTS,
        MCX_SEGMENTS,
        is_weekend,
        market_close_time_for_segment,
        market_open_time_for_segment,
        now_ist,
    )

    from app.services import holiday_service

    _log = _logging.getLogger(__name__)
    global _intraday_loop_stop
    _intraday_loop_stop = False

    groups = (
        ("INDIAN_EQUITY_FNO", INDIAN_EQUITY_FNO_SEGMENTS),
        ("MCX", MCX_SEGMENTS),
    )

    while not _intraday_loop_stop:
        try:
            now = now_ist()
            # A special session (Muhurat) is the day's only session, weekend or
            # not, so its group carries after IT closes, Sunday included.
            _ss_today = {
                ex: await holiday_service.special_session(ex, now.date()) for ex in ("NSE", "MCX")
            }
            if not is_weekend(now.date()) or any(_ss_today.values()):
                day_key = now.strftime("%Y%m%d")
                for group_name, group_set in groups:
                    _ss = _ss_today["MCX" if group_name == "MCX" else "NSE"]
                    if _ss is None and is_weekend(now.date()):
                        continue
                    # The calendar decides whether a session existed at all. On
                    # a full-day holiday nothing squares off and nothing
                    # settles, so an expiring contract cannot book against a
                    # price the exchange never printed.
                    if await holiday_service.is_market_holiday(
                        "MCX" if group_name == "MCX" else "NSE", now.date()
                    ):
                        continue
                    # Market OPEN: yesterday's carry goes back to intraday
                    # margin. Runs inside the session only (open <= now <
                    # close), so a restart late in the evening can't undo the
                    # carry the close sweep is about to book.
                    _open_key = f"OPEN:{group_name}"
                    _open_t = (
                        _ss[0] if _ss is not None
                        else market_open_time_for_segment(next(iter(group_set)))
                    )
                    _close_t0 = (
                        _ss[1] if _ss is not None
                        else market_close_time_for_segment(next(iter(group_set)))
                    )
                    if (
                        _open_t is not None
                        and _close_t0 is not None
                        and (_open_t.hour, _open_t.minute)
                        <= (now.hour, now.minute)
                        < (_close_t0.hour, _close_t0.minute)
                        and not await _rollover_already_done(_open_key, day_key)
                    ):
                        await _mark_rollover_done(_open_key, day_key)
                        try:
                            _osum = await convert_carry_to_intraday(group_set)
                            _log.info(
                                "carry_to_intraday_at_open",
                                extra={"group": group_name, **_osum},
                            )
                        except Exception:  # noqa: BLE001
                            _log.exception("carry_to_intraday_failed group=%s", group_name)
                    if await _rollover_already_done(group_name, day_key):
                        continue
                    close_t = (
                        _ss[1] if _ss is not None
                        else market_close_time_for_segment(next(iter(group_set)))
                    )
                    if close_t is None:
                        continue
                    # Fire N minutes after close. One minute is enough slack
                    # for straggler orders to settle; NSE/BSE gets a longer
                    # window so a trader can still square off manually after
                    # the bell before the engine carries the position or
                    # force-closes it for want of overnight margin.
                    fire_after = rollover_fire_after(close_t, group_name)
                    if (now.hour, now.minute) >= fire_after:
                        # Marked BEFORE the sweep, not after: the sweep places
                        # real orders and can take a while, and a restart in the
                        # middle of it would otherwise re-run the whole thing.
                        await _mark_rollover_done(group_name, day_key)

                        # Expiries settle FIRST (operator): a contract going out
                        # today must close, book its P&L and give its margin
                        # back BEFORE the carry sweep works out what the wallet
                        # can still hold. Its own loop runs hourly, so on its
                        # own it could easily land after this and leave the
                        # sweep sizing against margin that was about to be
                        # freed. Idempotent and gated on each segment's own
                        # close time, so calling it here is safe and a no-op
                        # when there is nothing to settle.
                        try:
                            from app.services.expiry_cleanup import cleanup_expired_once

                            _exp_sum = await cleanup_expired_once()
                            if _exp_sum.get("positions_settled"):
                                _log.info(
                                    "carry_expiry_settled_first",
                                    extra={"group": group_name, **_exp_sum},
                                )
                        except Exception:  # noqa: BLE001 — never block the carry
                            _log.warning(
                                "carry_expiry_presettle_failed group=%s",
                                group_name, exc_info=True,
                            )

                        summary = await convert_intraday_to_carry(group_set)
                        _log.info(
                            "intraday_to_carry_rolled",
                            extra={"group": group_name, **summary},
                        )
            # Crypto: 24×7 has NO calendar close, so its carry-forward fires at
            # the super-admin MARKET CONTROL close time (when set + enabled).
            # Runs all 7 days (crypto trades weekends). Same convert path as the
            # others: MIS→NRML carry, and force-close any position the wallet
            # can't carry (the operator's "no carry margin → auto close").
            try:
                from app.models.market_control import MarketControl
                from app.services import wallet_kinds
                from app.utils.time_utils import parse_hhmm as _parse_hhmm

                _ck = now.strftime("%Y%m%d")
                # Market OPEN for crypto is the super admin's Market Control
                # open time - without one crypto never carries, so there is
                # nothing to bring back.
                _mco = await MarketControl.find_one(MarketControl.segment_name == "CRYPTO")
                if (
                    _mco and _mco.enabled and _mco.open_time and _mco.close_time
                    and _in_session(
                        now, _parse_hhmm(_mco.open_time), _parse_hhmm(_mco.close_time)
                    )
                ):
                    await _open_flip_once(
                        "OPEN:CRYPTO", _ck,
                        set(wallet_kinds.segments_for_kind("CRYPTO")), _log,
                    )
                if not await _rollover_already_done("CRYPTO", _ck):
                    _mc = await MarketControl.find_one(MarketControl.segment_name == "CRYPTO")
                    if _mc and _mc.enabled and _mc.close_time:
                        _cct = _parse_hhmm(_mc.close_time)
                        if (now.hour, now.minute) >= (_cct.hour, _cct.minute + 1):
                            await _mark_rollover_done("CRYPTO", _ck)
                            _summary = await convert_intraday_to_carry(
                                set(wallet_kinds.segments_for_kind("CRYPTO"))
                            )
                            _log.info(
                                "intraday_to_carry_rolled",
                                extra={"group": "CRYPTO", **_summary},
                            )
            except Exception:  # noqa: BLE001
                _log.exception("crypto_carry_rollover_failed")

            # International 24×5 — forex, metals / energy, US stock and index
            # CFDs. They had NO carry at all: an intraday position stayed MIS
            # for ever and the overnight margin set for them (33.33× forex, 33×
            # commodities, 25× stocks / indices) was never applied, nor was a
            # position the wallet could not hold overnight ever squared
            # (operator, 4 Dec: "forex commodities me bhi cf ka flow banao").
            # Same sweep as MCX / NSE: MIS -> NRML at the overnight margin, the
            # unaffordable part squared oldest-first. It runs once per trading
            # day, after the segment's Market Control close when the super
            # admin has one set, otherwise just after the market's own
            # rollover at 17:00 New York (03:31 IST winter, 02:31 IST summer).
            try:
                from app.models.market_control import MarketControl
                from app.utils.time_utils import fx_rollover_due
                from app.utils.time_utils import parse_hhmm as _ph

                for _row, _segs in _INTL_CARRY_SEGMENTS.items():
                    _mc = await MarketControl.find_one(MarketControl.segment_name == _row)
                    # Market OPEN: the Market Control open time when the super
                    # admin set one (weekdays), else the moment the market is
                    # trading again after the 17:00 New York rollover - which
                    # after Friday's close is Sunday evening, so the weekend is
                    # held on carry margin.
                    if _mc and _mc.enabled and _mc.open_time and _mc.close_time:
                        if now.weekday() < 5 and _in_session(
                            now, _ph(_mc.open_time), _ph(_mc.close_time)
                        ):
                            await _open_flip_once(
                                f"OPEN:{_row}", now.strftime("%Y%m%d"), _segs, _log
                            )
                    else:
                        from datetime import time as _time

                        from app.utils.time_utils import NEW_YORK, fx_session_open

                        _ny = now.astimezone(NEW_YORK)
                        if fx_session_open(now) and not (
                            _time(17, 0) <= _ny.time() < _time(17, 30)
                        ):
                            await _open_flip_once(
                                f"OPEN:{_row}", _ny.strftime("%Y%m%d"), _segs, _log
                            )
                    if _mc and _mc.enabled and _mc.close_time:
                        _ct = _ph(_mc.close_time)
                        _due = (
                            now.strftime("%Y%m%d")
                            if now.weekday() < 5 and (now.hour, now.minute) > (_ct.hour, _ct.minute)
                            else None
                        )
                    else:
                        _due = fx_rollover_due(now)
                    if not _due or await _rollover_already_done(_row, _due):
                        continue
                    await _mark_rollover_done(_row, _due)
                    _summary = await convert_intraday_to_carry(_segs)
                    _log.info("intraday_to_carry_rolled", extra={"group": _row, **_summary})
            except Exception:  # noqa: BLE001
                _log.exception("intl_carry_rollover_failed")
        except Exception:  # noqa: BLE001
            _log.exception("intraday_to_carry_loop_failed")
        try:
            await _asyncio.sleep(interval_sec)
        except _asyncio.CancelledError:
            return
