"""Order service — accepts a request, runs the validator, blocks margin,
persists the order document, and (for MARKET) executes immediately."""

from __future__ import annotations

import logging
import secrets
from decimal import Decimal
from typing import Any

from beanie import PydanticObjectId
from bson import Decimal128

from app.core.exceptions import (
    AppError,
    InsufficientFundsError,
    NotFoundError,
    OrderRejectedError,
    ValidationFailedError,
)
from app.models._base import (
    OrderAction,
    OrderType,
    ProductType,
    Validity,
)
from app.models.order import (
    AppliedSettings,
    InstrumentRef,
    Order,
    OrderStatus,
)
from app.models.position import Position, PositionStatus
from app.models.user import User
from app.services import (
    instrument_service,
    matching_engine,
    order_validator,
    wallet_router,
    wallet_service,
)
from app.utils.decimal_utils import quantize_price, to_decimal
from app.utils.time_utils import now_utc

logger = logging.getLogger(__name__)


def _order_number() -> str:
    return f"O{now_utc().strftime('%y%m%d')}{secrets.token_hex(4).upper()}"


async def _range_ref(token: str) -> dict:
    """Today's high/low as they stand right now, to stamp on a resting order.

    The poller fires a parked level when the SESSION EXTREME reaches it, which
    catches a level the tape traded through with no LTP tick on the far side.
    That only holds against an extreme made SINCE the order was placed. An
    extreme made EARLIER is history: a BUY LIMIT parked below a low the day
    already printed would fire the instant it is accepted and fill hundreds of
    points under the live price — free money, paid by the operator, and it was
    being farmed (DIVISLAB BUY LIMIT 9200.25 filled with the market at 9308).

    Read from the leader's mirror, which is the same range the poller sees:
    the poller that matters runs on the leader and reads its `_state` directly,
    and the mirror is that state. A cold token leaves the stamp null, which
    turns the extreme fallback OFF for that order and leaves the plain LTP rule
    — the safe direction to fail in.
    """
    from bson import Decimal128 as _D128

    try:
        from app.services import market_data_service as _mds

        # `get_quote`, NOT `get_quote_instant`. The instant read is
        # zero-network by design: it looks at this worker's in-process
        # `_state`, and only the worker holding `leader:feed` ever fills that.
        # On the other four the read came back empty, no watermark was
        # stamped, and the range check below is gated on having one - so four
        # orders in five parked with the day-range trigger silently switched
        # OFF and could only ever fire on a sampled LTP.
        #
        # Which is exactly the report: "high ya low lag jaati hai par pending
        # order execute nahi hota." Measured on the live book, one of the two
        # resting orders had a watermark and the other did not.
        #
        # `get_quote` reads the leader's mirror and is cached, so every worker
        # now sees the same range. The position side (`_stamp_bracket_ref`)
        # has always used it; this brings the order side in line.
        q = await _mds.get_quote(token)
        hi = float(q.get("high") or 0)
        lo = float(q.get("low") or 0)
    except Exception:  # noqa: BLE001
        return {}
    # Both bounds or neither — a half-populated OHLC says nothing.
    if hi > 0 and lo > 0 and hi >= lo:
        return {"range_ref_high": _D128(str(hi)), "range_ref_low": _D128(str(lo))}
    return {}


async def restamp_range_ref(order: Order) -> None:
    """Re-stamp a resting order's day-range watermark after its level MOVED.

    The extreme fallback may only fire on an extreme made since the level was
    set (see `_should_fill`). A modify sets a NEW level, so the mark taken at
    placement is stale: hold on to it and a level moved to somewhere INSIDE
    today's range still reads as "beyond the mark" and fires the moment it is
    saved, at a price the market left hours ago. Operator: "high low ke beech
    me order modify hoke bhi mat lage."

    No fresh range (cold token) clears the mark rather than keeping the old
    one — that turns the fallback off and leaves the plain LTP rule, the same
    safe direction a never-stamped order takes.
    """
    ref = await _range_ref(order.instrument.token)
    order.range_ref_high = ref.get("range_ref_high")
    order.range_ref_low = ref.get("range_ref_low")


async def resolve_product_type(
    user: User, instrument: Any, product_type: ProductType
) -> ProductType:
    """The product type an order actually trades under.

    An order on an instrument the user ALREADY has an open position in takes
    that position's own product type, whatever the app sent. This book is
    netted: one instrument, one position, and a sell against a holding is a
    close, not a new short. But `apply_fill` matches on (user, token,
    PRODUCT), so a leg arriving under a different product finds nothing to
    net against and opens a second row facing the other way.

    That is what an overnight position looks like the next morning. The buy
    goes in as NRML and carries over; the next day the app sends the closing
    sell as MIS, and the user ends up holding a long and a short in the same
    contract instead of nothing. Operator: "10 quantity pehle se hain aur
    doosre din 10 sell karta hun to wo close ho jana chahiye, alag se
    position mat open ho."

    With no open position, equity still defaults to delivery — "equity me
    intraday ka section mat rahe, direct delivery me hi buy ho" — and every
    other segment keeps what it asked for.
    """
    from app.services import pledge_service as _pl

    existing = await Position.find_one(
        Position.user_id == user.id,
        Position.instrument.token == instrument.token,
        Position.status == PositionStatus.OPEN,
    )
    if existing is not None and getattr(existing, "product_type", None):
        return ProductType(str(getattr(existing.product_type, "value", existing.product_type)))
    if _pl.is_equity(getattr(instrument, "segment", None)):
        return ProductType.CNC
    return product_type


async def place_order(
    *,
    user: User,
    payload: dict[str, Any],
) -> Order:
    """Place a new order. Validates, blocks margin, persists, and (for MARKET) executes.

    Each major step is timed and the breakdown logged at INFO so we can see
    where latency comes from in production logs without attaching a profiler.
    Format: `order_perf step=<name> ms=<float>` — easy to grep + plot.
    """
    import time as _time

    t_start = _time.perf_counter()

    def _mark(name: str, since: float) -> float:
        elapsed_ms = (_time.perf_counter() - since) * 1000
        logger.info("order_perf step=%s ms=%.1f", name, elapsed_ms)
        return _time.perf_counter()

    # Inputs
    token = str(payload.get("token") or "").strip()
    if not token:
        raise ValidationFailedError("instrument token is required")

    t = _time.perf_counter()
    instrument = await instrument_service.get_by_token(token)
    t = _mark("get_instrument", t)
    if not instrument.is_tradable or instrument.is_halted or not instrument.is_active:
        raise ValidationFailedError("Instrument is not tradable")

    action = OrderAction(payload["action"])
    order_type = OrderType(payload["order_type"])
    product_type = await resolve_product_type(
        user, instrument, ProductType(payload["product_type"])
    )
    validity = Validity(payload.get("validity") or "DAY")
    lots = float(payload.get("lots") or 1)  # fractional for crypto/forex
    # For Infoway-quoted instruments (forex / metals / energy / indices /
    # stocks / crypto) the retail-CFD contract size table gives the right
    # `quantity = lots × contract_size`. Forex majors are 100,000 base
    # units / lot, spot gold is 100 troy oz / lot, USOIL is 1,000
    # barrels / lot — getting this right is the difference between a
    # 🪙1,000 margin lock and a 🪙10,000,000 one.
    # Use the dedicated lot-segment classifier rather than `is_usd_quoted_segment`.
    # The latter now always returns False (FX conversion disabled per broker
    # spec); for lot-table selection we still need to know whether the row
    # came from the Infoway feed, which is what `is_infoway_lot_segment`
    # answers.
    from app.services import lot_overrides
    from app.services.market_data_service import is_infoway_lot_segment

    # Super-admin lot sizes win over every table below; pick up another
    # worker's change before sizing this order.
    await lot_overrides.refresh()

    if is_infoway_lot_segment(instrument.segment):
        from app.services.infoway_lots import btc_option_lot_size, get_infoway_lot_size

        # A BTC option is 1 unit / lot; without this it fell to the crypto
        # coin default (100) and went in at 100× what the panel showed.
        canonical_infoway = btc_option_lot_size(
            instrument.symbol, instrument.segment
        ) or get_infoway_lot_size(instrument.symbol, instrument.segment)
        stored = max(1, int(instrument.lot_size or 1))
        lot_size = canonical_infoway or stored
        # Heal stored row inline if it disagrees so positions/segment-
        # settings responses surface the same number.
        if canonical_infoway and int(instrument.lot_size or 0) != canonical_infoway:
            instrument.lot_size = canonical_infoway
            try:
                await instrument.save()
            except Exception:
                pass
    else:
        # For Indian index F&O the canonical exchange lot (NIFTY=75,
        # BANKNIFTY=35, SENSEX=20…) wins over whatever's stored on the
        # Instrument row. The DB value can be stale (auto-created from a
        # half-warm Zerodha CSV cache → 1) or outdated (old NIFTY=50
        # contracts) — using it would silently undercount quantity and
        # break the user's position size. The canonical helper is the
        # single source of truth here, AND we persist the corrected value
        # back to the Instrument row so segment-settings / positions
        # responses see the same number without depending on the startup
        # backfill having run.
        from app.models._base import InstrumentType
        from app.services.index_lots import get_canonical_lot_size

        is_fno = instrument.instrument_type in (
            InstrumentType.CE,
            InstrumentType.PE,
            InstrumentType.FUT,
        )
        if is_fno:
            ex_val = (
                instrument.exchange.value
                if hasattr(instrument.exchange, "value")
                else str(instrument.exchange)
            )
            stored_lot = max(1, int(instrument.lot_size or 1))
            # Source of truth depends on exchange:
            #   • MCX → canonical MCX_LOT_SIZES table.
            #   • NSE / BSE F&O → live Zerodha CSV. We look up by token
            #     in the in-memory instruments cache (refreshed on every
            #     boot) so a stale DB row can't trade against the wrong
            #     lot the day after an exchange revision.
            authoritative_lot: int | None = None
            admin_lot = lot_overrides.indian_lot(instrument.symbol, instrument.name)
            if admin_lot:
                authoritative_lot = admin_lot
            elif ex_val == "MCX":
                authoritative_lot = get_canonical_lot_size(
                    instrument.symbol,
                    instrument.name,
                    exchange=ex_val,
                    instrument_type=instrument.instrument_type.value,
                )
            else:
                from app.services.zerodha_service import zerodha as _zerodha

                kite_ex = {"NSE": "NFO", "BSE": "BFO"}.get(ex_val, ex_val)
                csv_cache = _zerodha._instruments_cache.get(kite_ex, [])
                try:
                    tok_int = int(instrument.token)
                except (TypeError, ValueError):
                    tok_int = None
                if tok_int is not None and csv_cache:
                    match = next(
                        (r for r in csv_cache if int(r.get("token") or 0) == tok_int),
                        None,
                    )
                    if match is not None:
                        csv_lot = int(match.get("lotSize") or 0)
                        if csv_lot > 0:
                            authoritative_lot = csv_lot
            lot_size = authoritative_lot or stored_lot
            # Heal stored row inline (idempotent) so subsequent reads —
            # /instruments/{token}, /segment-settings/effective, position
            # enrichment — return the same lot without waiting for the
            # next boot-time backfill.
            if authoritative_lot and int(instrument.lot_size or 0) != authoritative_lot:
                instrument.lot_size = authoritative_lot
                try:
                    await instrument.save()
                except Exception:
                    pass
        else:
            # Equity / index spot — always 1 share = 1 lot. If a stale
            # row stored lot_size > 1 (e.g. from a bad ETF marketlot
            # import), heal it inline so order math agrees with display.
            lot_size = 1
            if int(instrument.lot_size or 0) != 1:
                instrument.lot_size = 1
                try:
                    await instrument.save()
                except Exception:
                    pass

    # Squareoff override: when the caller (manual close / risk-auto-flatten /
    # SL-TP trigger) sends an explicit `force_quantity`, that wins over the
    # lots × lot_size math. Without this, closing a legacy position whose
    # stored quantity is `lots × 1 = 1` against the new canonical lot (75)
    # would try to SELL 75 of a 1-qty position — leaving a phantom -74
    # short, or rejecting outright. We always want squareoff to flatten
    # exactly what's open.
    force_qty_raw = payload.get("force_quantity")
    if force_qty_raw is not None:
        try:
            force_quantity = float(force_qty_raw)
        except (TypeError, ValueError):
            force_quantity = 0.0
    else:
        force_quantity = 0.0

    if force_quantity > 0:
        quantity = force_quantity
        # Recompute `lots` so downstream brokerage / margin math uses a
        # consistent pair (lots × lot_size ≈ quantity). Falls back to
        # quantity when lot_size is 1 to avoid divide-by-anything weirdness.
        lots = quantity / lot_size if lot_size > 0 else quantity
    else:
        quantity = lots * lot_size
    logger.info(
        "order_lot_resolved symbol=%s instrument_type=%s segment=%s stored_lot=%s resolved_lot=%s lots=%s qty=%s",
        instrument.symbol,
        getattr(instrument.instrument_type, "value", instrument.instrument_type),
        instrument.segment,
        instrument.lot_size,
        lot_size,
        lots,
        quantity,
    )
    price = to_decimal(payload.get("price") or 0)
    trigger = to_decimal(payload.get("trigger_price") or 0)
    # ── Snap the typed price to the contract's tick ───────────────────
    # `tick_size` has been stored on every Instrument since the beginning and
    # `quantize_price` has existed the whole time, but nothing ever called it,
    # so a limit or stop could rest at a price the contract does not trade at.
    # Operator wants MCX GOLD / SILVER / CRUDEOIL / COPPER futures in whole
    # rupees; `instrument_service.tick_size_for` is what sets those to 1.
    #
    # ENTRY PRICES ONLY - what the user typed. The fill price is whatever the
    # feed prints and is deliberately left alone: rounding a fill would move
    # realised P&L away from the market by up to half a tick on every trade.
    # A market order carries no price, so this is a no-op for it.
    _tick = to_decimal(getattr(instrument, "tick_size", 0) or 0)
    if _tick > 0:
        if price > 0:
            price = quantize_price(price, tick_size=_tick)
        if trigger > 0:
            trigger = quantize_price(trigger, tick_size=_tick)
    is_amo = bool(payload.get("is_amo") or False)
    is_squareoff = bool(payload.get("is_squareoff") or False)
    # Optional system close tag (risk_enforcer SL/TP/stop-out, admin force-
    # close) — stamped on the Order so the Orders monitor can show WHY it
    # closed. None for ordinary opens; order_reason_code derives those.
    close_reason = payload.get("close_reason") or None
    if close_reason:
        close_reason = str(close_reason).upper()
    segment_type = instrument.segment

    # Optional bracket-order legs (auto SL + target after entry fills)
    raw_sl = payload.get("stop_loss")
    raw_tp = payload.get("target")
    # Same tick as the entry price above — a bracket leg is a typed price too,
    # and one resting off-tick is a level the contract can never print.
    bracket_sl = instrument_service.snap_price(instrument, raw_sl)
    bracket_tp = instrument_service.snap_price(instrument, raw_tp)

    # Client-supplied bid/ask snapshot (see schemas.PlaceOrderRequest). Used
    # by the validator's margin calc and by the matching engine's fill so
    # both agree on a single price for this trade.
    expected_raw = payload.get("expected_price")
    expected_price = (
        to_decimal(expected_raw) if expected_raw not in (None, "", 0, 0.0) else None
    )

    # Operator-forced fill price (admin Market-Watch "Manual" order). When
    # present the matching engine fills at EXACTLY this price, bypassing the
    # slippage cap — see matching_engine.execute_market_order. Admin-only
    # path (set on the server in admin/marketwatch.py), never user-supplied.
    force_fill_raw = payload.get("force_fill_price")
    force_fill_price = (
        to_decimal(force_fill_raw) if force_fill_raw not in (None, "", 0, 0.0) else None
    )

    # Validate. When validation fails we still want a paper trail —
    # the admin Orders monitor's "Rejected Orders" tab is empty by
    # design without this, because the validator throws BEFORE any
    # Order doc is created. Operator-flagged 21-May: "rejected ka
    # reason ke sath aaye kyu nahi aa raha". Persist a stub Order
    # with status=REJECTED + the exception's code/message so the tab
    # has rows to show, then re-raise so the API surface still returns
    # the same 400 + machine-readable code the client expects.
    try:
        # Reject a bracket leg on the WRONG side of the live market up front — it
        # would be "already hit" the instant it's stored, and the engine fills
        # SL/TP at EXACTLY the leg price, booking a fill at a price the market
        # never traded (fake P&L). Shared guard, same one the SL/TP-edit
        # endpoints use. ref = client's expected price, else the live LTP.
        if bracket_sl is not None or bracket_tp is not None:
            _bd_ref = expected_price
            if _bd_ref is None or to_decimal(_bd_ref) <= 0:
                try:
                    from app.services.market_data_service import get_ltp as _bd_ltp

                    _bd_ref = await _bd_ltp(instrument.token)
                except Exception:  # noqa: BLE001
                    _bd_ref = None
            # SL may not sit inside the Sell–Buy spread (client, 3 Dec).
            _bd_bid, _bd_ask = (
                await order_validator.live_bid_ask(instrument.token)
                if bracket_sl is not None
                else (None, None)
            )
            _bd_msg = order_validator.bracket_direction_error(
                action, _bd_ref, sl=bracket_sl, tp=bracket_tp, bid=_bd_bid, ask=_bd_ask
            )
            if _bd_msg:
                raise OrderRejectedError(_bd_msg, code="BRACKET_WRONG_SIDE")

        validated = await order_validator.validate(
            user=user,
            instrument=instrument,
            segment_type=segment_type,
            action=action,
            order_type=order_type,
            product_type=product_type,
            lots=lots,
            quantity=quantity,
            price=price,
            trigger_price=trigger,
            is_amo=is_amo,
            is_squareoff=is_squareoff,
            expected_price=expected_price,
            bracket_sl=bracket_sl,
            bracket_tp=bracket_tp,
        )
    except (OrderRejectedError, InsufficientFundsError, ValidationFailedError) as ve:
        # Best-effort persistence — never let the audit row blow up the
        # original 400 response the caller is waiting for.
        try:
            instr_ref = InstrumentRef(
                token=instrument.token,
                symbol=instrument.symbol,
                trading_symbol=instrument.trading_symbol,
                exchange=instrument.exchange,
                segment=instrument.segment,
                lot_size=lot_size,
                tick_size=instrument.tick_size,
            )
            rejected = Order(
                order_number=_order_number(),
                user_id=user.id,  # type: ignore[arg-type]
                instrument=instr_ref,
                action=action,
                order_type=order_type,
                product_type=product_type,
                validity=validity,
                lots=lots,
                quantity=quantity,
                pending_quantity=0,
                price=Decimal128(str(price)),
                trigger_price=Decimal128(str(trigger)),
                margin_blocked=Decimal128("0"),
                status=OrderStatus.REJECTED,
                rejection_reason=str(ve.message),
                rejection_code=str(getattr(ve, "code", None) or "ORDER_REJECTED"),
                is_amo=is_amo,
                is_squareoff=is_squareoff,
                is_demo=bool(getattr(user, "is_demo", False)),
                placed_by=user.id,  # type: ignore[arg-type]
                placed_from=str(payload.get("placed_from") or "WEB"),
                bracket_stop_loss=Decimal128(str(bracket_sl)) if bracket_sl is not None else None,
                bracket_target=Decimal128(str(bracket_tp)) if bracket_tp is not None else None,
            )
            await rejected.insert()
            logger.info(
                "order_rejected_persisted user=%s symbol=%s code=%s",
                user.id,
                instrument.symbol,
                rejected.rejection_code,
            )
        except Exception:
            logger.exception("order_rejected_persist_failed user=%s symbol=%s", user.id, instrument.symbol)
        raise
    t = _mark("validate", t)

    # Fyers price check (added at the client's request and suggestion) —
    # snapshot Zerodha + Fyers NOW, at placement, in the background. The
    # market fill takes Fyers' price when it is in the broker's favour. Skipped
    # for AMO (no live fill) and admin Manual orders (force_fill_price is a
    # negotiated price, not the market). Demo accounts get it too (operator,
    # 7 Dec: demo was skipped, so the rule looked broken when tested there).
    # ponytail: demo shares the Fyers 45/min cap with real accounts; give demo
    # its own lower cap if bursts ever leave real fills NOT_CHECKED.
    fyers_check = None
    if order_type == OrderType.MARKET and not is_amo and force_fill_price is None:
        from app.services import fyers_price_check

        fyers_check = fyers_price_check.start(instrument)

    # Block margin for any order that OPENS / increases exposure — a new
    # long (BUY) OR a new short (SELL-to-open, e.g. option writing / short
    # futures). The validator already returns margin_required = 0 for
    # reducing / closing / squareoff legs, so gating purely on `margin > 0`
    # locks opens of EITHER side while leaving closes untouched.
    #
    # The earlier `action == OrderAction.BUY` gate NEVER locked margin on a
    # SELL-to-open, so available_balance was never decremented on shorts —
    # every subsequent short's affordability check saw the full balance and
    # passed, letting a user open unlimited short lots with no funds. The
    # wallet only went negative LATER when the periodic used_margin reconcile
    # summed the positions' margin_used. Locking here (via the atomic
    # block_margin) makes the affordability check actually gate short opens.
    #
    # Delivery pledge: the part of an F&O margin backed by pledged shares is
    # not cash. It is never locked in the wallet — only recorded on the order
    # (and then the position), which is what pledge_service sums as "used".
    margin_pledge = validated.margin_pledge
    margin = validated.margin_required - margin_pledge
    if margin > 0:
        await wallet_router.block_margin(user.id, segment_type, margin)  # type: ignore[arg-type]
        t = _mark("block_margin", t)

    # Persist
    instr_ref = InstrumentRef(
        token=instrument.token,
        symbol=instrument.symbol,
        trading_symbol=instrument.trading_symbol,
        exchange=instrument.exchange,
        segment=instrument.segment,
        lot_size=lot_size,  # canonical (resolved above) — never the raw DB value
        tick_size=instrument.tick_size,
    )
    applied = AppliedSettings(**validated.settings)
    order = Order(
        order_number=_order_number(),
        user_id=user.id,  # type: ignore[arg-type]
        instrument=instr_ref,
        action=action,
        order_type=order_type,
        product_type=product_type,
        validity=validity,
        lots=lots,
        quantity=quantity,
        pending_quantity=quantity,
        price=Decimal128(str(price)),
        trigger_price=Decimal128(str(trigger)),
        margin_blocked=Decimal128(str(margin)),
        margin_pledge=Decimal128(str(margin_pledge)),
        is_pledge=validated.is_pledge,
        status=OrderStatus.PENDING,
        is_amo=is_amo,
        is_squareoff=is_squareoff,
        is_demo=bool(getattr(user, "is_demo", False)),
        close_reason=close_reason,
        applied_settings=applied,
        placed_by=user.id,  # type: ignore[arg-type]
        placed_from=str(payload.get("placed_from") or "WEB"),
        bracket_stop_loss=Decimal128(str(bracket_sl)) if bracket_sl is not None else None,
        bracket_target=Decimal128(str(bracket_tp)) if bracket_tp is not None else None,
        **(await _range_ref(instrument.token)),
    )
    await order.insert()
    t = _mark("insert_order", t)

    # Execute or park
    if order_type == OrderType.MARKET and not is_amo:
        try:
            fill = await matching_engine.execute_market_order(
                order,
                cached_ltp=validated.ltp,
                cached_netting=validated.netting_settings,
                expected_price=expected_price,
                force_fill_price=force_fill_price,
                # The Fyers quote requested at placement: the fill uses it
                # when it is back and sane (operator, 26 Nov).
                fyers_task=fyers_check,
            )
        except (OrderRejectedError, InsufficientFundsError, ValidationFailedError) as _exec_err:
            if fyers_check is not None:
                fyers_price_check.cancel(fyers_check)
            # Matching engine failed AFTER the Order was already persisted as
            # PENDING. Mark it REJECTED so the Orders tab shows a reason and
            # the order doesn't stay permanently stuck in PENDING state.
            try:
                order.status = OrderStatus.REJECTED
                order.rejection_reason = str(_exec_err.message)
                order.rejection_code = str(getattr(_exec_err, "code", None) or "EXECUTION_FAILED")
                order.pending_quantity = 0
                await order.save()
            except Exception:
                logger.exception("order_exec_failed_status_update_failed order=%s", order.id)
            # Release margin if it was blocked for this order
            if margin > 0:
                try:
                    await wallet_router.release_margin(user.id, segment_type, margin)  # type: ignore[arg-type]
                except Exception:
                    logger.exception("order_exec_failed_unblock_margin_failed order=%s", order.id)
            raise
        _mark("execute_market", t)
        if fyers_check is not None:
            from app.utils.background import fire_and_forget as _ff

            _ff(
                fyers_price_check.finish(fyers_check, order=order, trade=fill, user=user),
                label="fyers_price_check",
            )
    else:
        order.status = OrderStatus.OPEN
        await order.save()
        _mark("park_pending", t)

    total_ms = (_time.perf_counter() - t_start) * 1000
    logger.info(
        "order_perf step=TOTAL ms=%.1f action=%s symbol=%s qty=%s",
        total_ms, action.value, instrument.symbol, quantity,
    )

    # Fan out to the admin dashboard so Orders + Positions tabs refresh
    # without F5 the moment any user places a trade. These are pure WS
    # side-effects — FIRE-AND-FORGET so the trader's place-order response
    # isn't gated on 1-3 sequential Redis publishes (each ~tens of ms when
    # Redis is warm, more when it's not). The admin dashboard still updates
    # a few ms later; the user's fill is already returned.
    # Wrapped so a missing/broken background helper can NEVER fail the
    # order placement itself — these are dashboard-refresh pings only.
    try:
        from app.services.admin_events import publish_admin_event
        from app.utils.background import fire_and_forget

        fire_and_forget(
            publish_admin_event(
                "order_update",
                {
                    "event": "placed",
                    "user_id": str(user.id),
                    "order_id": str(order.id),
                    "status": order.status.value,
                },
            ),
            label="order_update",
        )
        # An immediate-market order also produces fills, which mutate
        # positions + wallet — surface those so the admin's Positions and
        # P&L cards update in the same tick as the Orders table.
        if order_type == OrderType.MARKET and not is_amo:
            fire_and_forget(
                publish_admin_event(
                    "position_update",
                    {"event": "fill", "user_id": str(user.id), "order_id": str(order.id)},
                ),
                label="position_update",
            )
            fire_and_forget(
                publish_admin_event(
                    "wallet_update",
                    {"user_id": str(user.id)},
                ),
                label="wallet_update",
            )
    except Exception:
        logger.exception("admin_event_publish_schedule_failed")

    return order


async def cancel(user_id: PydanticObjectId, order_id: str) -> Order:
    o = await Order.get(PydanticObjectId(order_id))
    if o is None or o.user_id != user_id:
        raise NotFoundError("Order not found")
    return await matching_engine.cancel_order(o, reason="USER_CANCELLED")


async def admin_force_cancel(order_id: str, *, reason: str = "ADMIN_FORCE_CANCEL") -> Order:
    o = await Order.get(PydanticObjectId(order_id))
    if o is None:
        raise NotFoundError("Order not found")
    return await matching_engine.cancel_order(o, reason=reason)


async def list_for_user(
    user_id: PydanticObjectId, *, status: str | None = None, limit: int = 100, skip: int = 0
) -> list[Order]:
    q: dict[str, Any] = {"user_id": user_id}
    if status:
        q["status"] = status
    return (
        await Order.find(q).sort("-created_at").skip(skip).limit(limit).to_list()
    )


async def list_all(*, status: str | None = None, limit: int = 100, skip: int = 0) -> list[Order]:
    q: dict[str, Any] = {}
    if status:
        q["status"] = status
    return await Order.find(q).sort("-created_at").skip(skip).limit(limit).to_list()
