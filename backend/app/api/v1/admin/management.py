"""Super-admin-only management surface.

Creates and configures sub-admins, assigns users to them, and runs the
weekly P&L-share settlement. Existing /api/v1/admin/* endpoints are
untouched in behavior — they only gain a scoping wrapper that applies to
ADMIN-role callers (handled in those routers, not here).
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal

from beanie import PydanticObjectId
from fastapi import APIRouter, HTTPException

from app.core.dependencies import CurrentAdmin, SuperAdmin
from app.models.user import User, UserRole
from app.models.wallet import Wallet
from app.schemas.admin.management import (
    AssignUserRequest,
    BulkAssignRequest,
    CreateSubAdminRequest,
    MarkPaidRequest,
    RecomputeSettlementRequest,
    ResetPasswordRequest,
    SettlementDTO,
    SubAdminDTO,
    UpdatePermissionsRequest,
    UpdateFixedBrokerageRequest,
    UpdatePnlShareRequest,
    UpdateSubAdminRequest,
)
from app.schemas.common import APIResponse
from app.services import admin_security_service
from app.services import admin_management_service as mgmt
from app.services import admin_settlement_service as stl
from app.utils.time_utils import IST

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/management", tags=["admin-management"])


# ── Serialization helpers ────────────────────────────────────────────
async def _ser_sub_admin(sa: User) -> SubAdminDTO:
    return SubAdminDTO(
        id=str(sa.id),
        user_code=sa.user_code,
        full_name=sa.full_name,
        email=sa.email,
        mobile=sa.mobile,
        status=sa.status.value,
        permissions=sa.admin_permissions,
        pnl_share_pct=str(sa.pnl_share_pct) if sa.pnl_share_pct is not None else "0",
        brokerage_share_pct=(
            str(sa.admin_brokerage_share_pct)
            if getattr(sa, "admin_brokerage_share_pct", None) is not None
            else None
        ),
        is_fixed_brokerage=bool(getattr(sa, "is_fixed_brokerage", False)),
        fixed_brokerage_unit=getattr(sa, "fixed_brokerage_unit", None),
        fixed_brokerage_rate=(
            str(sa.fixed_brokerage_rate)
            if getattr(sa, "fixed_brokerage_rate", None) is not None
            else None
        ),
        can_edit_expiry_settings=bool(getattr(sa, "can_edit_expiry_settings", False)),
        trading_referral_enabled=bool(getattr(sa, "trading_referral_enabled", True)),
        games_allowed=bool(getattr(sa, "games_allowed", True)),
        real_id_limit=getattr(sa, "real_id_limit", None),
        real_user_count=await mgmt.count_real_users(sa.id),
        no_self_brokerage=bool(getattr(sa, "no_self_brokerage", False)),
        user_count=await mgmt.count_assigned_users(sa.id),
        broker_count=await mgmt.count_assigned_brokers(sa.id),
        created_at=sa.created_at,
    )


def _ser_settlement(row, sa: User | None) -> SettlementDTO:
    return SettlementDTO(
        id=str(row.id),
        sub_admin_id=str(row.sub_admin_id),
        sub_admin_name=sa.full_name if sa else None,
        sub_admin_code=sa.user_code if sa else None,
        period_start=row.period_start,
        period_end=row.period_end,
        user_count=row.user_count,
        gross_user_loss_inr=str(row.gross_user_loss_inr),
        gross_user_profit_inr=str(row.gross_user_profit_inr),
        total_brokerage_inr=str(row.total_brokerage_inr),
        net_house_pnl_inr=str(row.net_house_pnl_inr),
        pnl_share_pct_snapshot=str(row.pnl_share_pct_snapshot),
        sub_admin_share_inr=str(row.sub_admin_share_inr),
        status=row.status.value,
        finalized_at=row.finalized_at,
        paid_at=row.paid_at,
        notes=row.notes,
        frozen=row.is_frozen(),
    )


def demo_visibility_scope(admin: User) -> dict:
    """Mongo clause restricting the Demo section to who may see it.

      SUPER_ADMIN → ``{}``, the whole platform.
      BROKER      → only accounts that picked THIS broker at signup. Matched
                    on ``assigned_broker_id`` EXACTLY, never through
                    ``broker_ancestry``, so a parent broker cannot see a
                    sub-broker's signups.
      anyone else → raises. Notably the ADMIN who owns the broker: they are
                    deliberately NOT shown their broker's demo pipeline
                    (operator decision, 2026-08-11).

    Enforced server-side, not just by hiding the nav item — the endpoint is
    reachable directly with any admin-tier token.
    """
    from app.core.exceptions import InsufficientPermissionsError

    if admin.role == UserRole.SUPER_ADMIN:
        return {}
    if admin.role == UserRole.BROKER:
        return {"assigned_broker_id": admin.id}
    raise InsufficientPermissionsError(
        "Demo accounts are visible to the super admin and to the broker the "
        "account signed up under"
    )


# ── Sub-admin CRUD ───────────────────────────────────────────────────
@router.get("/demo", response_model=APIResponse[dict])
async def list_demo_accounts(
    admin: CurrentAdmin,
    kind: str = "users",
    status: str = "pending",
    q: str | None = None,
    page: int = 1,
    page_size: int = 50,
):
    """Demo accounts, split converted vs still-demo.

    - ``kind``   = "users" (role CLIENT) | "brokers" (role BROKER)
    - ``status`` = "pending" (still a demo, ``is_demo=True``) |
                   "converted" (``demo_converted_at`` set, now real)

    VISIBILITY — SUPER_ADMIN and the demo signup's OWN broker only:

      * SUPER_ADMIN → every demo account on the platform.
      * BROKER      → only accounts whose ``assigned_broker_id`` IS this
                      broker, i.e. the ones that picked them at signup.
                      Matched EXACTLY, not through ``broker_ancestry``, so a
                      parent broker does not see a sub-broker's signups.
      * ADMIN       → 403. Deliberate: the admin who owns the broker is NOT
                      shown their broker's demo pipeline (operator decision,
                      2026-08-11). Enforced here rather than only hiding the
                      nav item, since the endpoint is reachable directly.

    Also returns head-counts for all four tabs so the UI can badge them.
    """
    import re as _re

    # Applied to BOTH the page query and every tab count — otherwise a broker
    # would see their own rows but the platform-wide badge numbers.
    scope = demo_visibility_scope(admin)

    role = UserRole.BROKER.value if kind == "brokers" else UserRole.CLIENT.value
    query: dict = {"role": role, **scope}
    if status == "converted":
        query["demo_converted_at"] = {"$ne": None}
    else:
        query["is_demo"] = True
    if q:
        rx = _re.compile(_re.escape(q.strip()), _re.IGNORECASE)
        query["$or"] = [{"email": rx}, {"mobile": rx}, {"user_code": rx}, {"full_name": rx}]

    total = await User.find(query).count()
    rows = (
        await User.find(query)
        .sort("-created_at")
        .skip((page - 1) * page_size)
        .limit(page_size)
        .to_list()
    )
    wallets = await Wallet.find({"user_id": {"$in": [r.id for r in rows]}}).to_list()
    wmap = {str(w.user_id): w for w in wallets}
    items = []
    for u in rows:
        w = wmap.get(str(u.id))
        items.append(
            {
                "id": str(u.id),
                "user_code": u.user_code,
                "full_name": u.full_name,
                "email": u.email,
                "mobile": u.mobile,
                "role": u.role.value,
                "is_demo": bool(u.is_demo),
                "created_at": u.created_at.isoformat() if u.created_at else None,
                "converted_at": u.demo_converted_at.isoformat() if u.demo_converted_at else None,
                "wallet_balance": str(w.available_balance) if w else "0",
            }
        )

    async def _count(r: str, conv: bool) -> int:
        base: dict = {"role": r, **scope}
        if conv:
            base["demo_converted_at"] = {"$ne": None}
        else:
            base["is_demo"] = True
        return await User.find(base).count()

    counts = {
        "users_pending": await _count(UserRole.CLIENT.value, False),
        "users_converted": await _count(UserRole.CLIENT.value, True),
        "brokers_pending": await _count(UserRole.BROKER.value, False),
        "brokers_converted": await _count(UserRole.BROKER.value, True),
    }
    return APIResponse(
        data={
            "items": items,
            "counts": counts,
            "meta": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": (total + page_size - 1) // page_size,
            },
        }
    )


@router.get("/sub-admins", response_model=APIResponse[dict])
async def list_sub_admins(
    admin: SuperAdmin,
    q: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
):
    rows, total = await mgmt.list_sub_admins(
        status=status, q=q, page=page, page_size=page_size
    )
    items = [await _ser_sub_admin(sa) for sa in rows]
    return APIResponse(
        data={
            "items": items,
            "meta": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": (total + page_size - 1) // page_size,
            },
        }
    )


@router.post("/sub-admins", response_model=APIResponse[SubAdminDTO])
async def create_sub_admin(payload: CreateSubAdminRequest, admin: SuperAdmin):
    sa = await mgmt.create_sub_admin(
        email=payload.email,
        mobile=payload.mobile,
        password=payload.password,
        full_name=payload.full_name,
        permissions=payload.permissions,
        pnl_share_pct=payload.pnl_share_pct,
        brokerage_share_pct=payload.brokerage_share_pct,
        is_fixed_brokerage=payload.is_fixed_brokerage,
        fixed_brokerage_unit=payload.fixed_brokerage_unit,
        fixed_brokerage_rate=payload.fixed_brokerage_rate,
        no_self_brokerage=payload.no_self_brokerage,
        created_by=admin.id,
    )
    # Optional opening float — SA funds it from kuber/main (best-effort; the
    # sub-admin is created regardless, and can be funded later via fund flow).
    if payload.opening_fund and payload.opening_fund > 0:
        try:
            from app.services import admin_fund_service

            await admin_fund_service.add_funds(admin, sa.id, payload.opening_fund, description="Opening fund", payment_mode="CASH")
        except Exception:
            logger.exception("opening_fund_failed sub_admin=%s", sa.id)
    return APIResponse(data=await _ser_sub_admin(sa))


@router.get("/sub-admins/{sub_admin_id}", response_model=APIResponse[SubAdminDTO])
async def get_sub_admin(sub_admin_id: str, admin: SuperAdmin):
    sa = await mgmt._get_sub_admin_or_404(sub_admin_id)
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put("/sub-admins/{sub_admin_id}", response_model=APIResponse[SubAdminDTO])
async def update_sub_admin(
    sub_admin_id: str, payload: UpdateSubAdminRequest, admin: SuperAdmin
):
    sa = await mgmt.update_sub_admin(
        sub_admin_id,
        full_name=payload.full_name,
        actor_id=admin.id,
        email=payload.email,
        mobile=payload.mobile,
    )
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put(
    "/sub-admins/{sub_admin_id}/permissions", response_model=APIResponse[SubAdminDTO]
)
async def update_permissions(
    sub_admin_id: str, payload: UpdatePermissionsRequest, admin: SuperAdmin
):
    sa = await mgmt.update_permissions(sub_admin_id, payload.permissions, admin.id)
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put(
    "/sub-admins/{sub_admin_id}/pnl-share", response_model=APIResponse[SubAdminDTO]
)
async def update_pnl_share(
    sub_admin_id: str, payload: UpdatePnlShareRequest, admin: SuperAdmin
):
    sa = await mgmt.set_pnl_share(
        sub_admin_id, payload.pct, admin.id, brokerage_share_pct=payload.brokerage_share_pct
    )
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put(
    "/sub-admins/{sub_admin_id}/fixed-brokerage", response_model=APIResponse[SubAdminDTO]
)
async def update_fixed_brokerage(
    sub_admin_id: str, payload: UpdateFixedBrokerageRequest, admin: SuperAdmin
):
    """Set / update an admin's fixed-brokerage config (Account 2 flow)."""
    sa = await mgmt.set_admin_fixed_brokerage(
        sub_admin_id,
        payload.is_fixed_brokerage,
        payload.fixed_brokerage_unit,
        payload.fixed_brokerage_rate,
        admin.id,
    )
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put(
    "/sub-admins/{sub_admin_id}/expiry-edit-allowed", response_model=APIResponse[SubAdminDTO]
)
async def set_expiry_edit_allowed(
    sub_admin_id: str, payload: dict, admin: SuperAdmin
):
    """Super-admin toggles whether this admin may edit its own expiry settings
    (default OFF → the admin is locked to the super-admin's expiry config)."""
    sa = await mgmt.set_admin_expiry_edit_allowed(
        sub_admin_id, bool(payload.get("allowed")), admin.id
    )
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put(
    "/sub-admins/{sub_admin_id}/trading-referral-enabled",
    response_model=APIResponse[SubAdminDTO],
)
async def set_trading_referral_enabled(
    sub_admin_id: str, payload: dict, admin: SuperAdmin
):
    """Super-admin switches TRADING-REFERRAL income ON/OFF for this admin's whole
    client base at once (default ON). OFF → no client under this admin earns a
    trading-referral reward until switched back on."""
    sa = await mgmt.set_admin_trading_referral_enabled(
        sub_admin_id, bool(payload.get("enabled")), admin.id
    )
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put(
    "/sub-admins/{sub_admin_id}/games-allowed", response_model=APIResponse[SubAdminDTO]
)
async def set_games_allowed(sub_admin_id: str, payload: dict, admin: SuperAdmin):
    """Super-admin switches games ON/OFF for this admin's whole pool."""
    sa = await mgmt.set_admin_games_allowed(
        sub_admin_id, bool(payload.get("enabled")), admin.id
    )
    return APIResponse(data=await _ser_sub_admin(sa))


@router.put(
    "/sub-admins/{sub_admin_id}/real-id-limit", response_model=APIResponse[SubAdminDTO]
)
async def set_real_id_limit(sub_admin_id: str, payload: dict, admin: SuperAdmin):
    """Super-admin sets how many REAL client IDs this admin's pool may hold.
    Body: {"limit": int | null} — null = unlimited."""
    raw = payload.get("limit")
    if raw in (None, ""):
        limit = None
    else:
        try:
            limit = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="ID count must be a whole number.")
    sa = await mgmt.set_admin_real_id_limit(sub_admin_id, limit, admin.id)
    return APIResponse(data=await _ser_sub_admin(sa))


@router.post(
    "/sub-admins/{sub_admin_id}/block", response_model=APIResponse[SubAdminDTO]
)
async def block_sub_admin(sub_admin_id: str, admin: SuperAdmin):
    sa = await mgmt.block_sub_admin(sub_admin_id, admin.id)
    return APIResponse(data=await _ser_sub_admin(sa))


@router.post(
    "/sub-admins/{sub_admin_id}/unblock", response_model=APIResponse[SubAdminDTO]
)
async def unblock_sub_admin(sub_admin_id: str, admin: SuperAdmin):
    sa = await mgmt.unblock_sub_admin(sub_admin_id, admin.id)
    return APIResponse(data=await _ser_sub_admin(sa))


@router.delete(
    "/sub-admins/{sub_admin_id}",
    response_model=APIResponse[dict],
)
async def delete_sub_admin(
    sub_admin_id: PydanticObjectId,
    actor: SuperAdmin,
):
    """Permanently delete a sub-admin (super-admin only). Reassigns the
    sub-admin's users back to the platform pool, ENDs any active P&L
    sharing agreements, then removes the user row."""
    await mgmt.delete_sub_admin(sub_admin_id, actor_id=actor.id)
    return APIResponse(data={"deleted": str(sub_admin_id)})


@router.post(
    "/sub-admins/{sub_admin_id}/reset-password",
    response_model=APIResponse[dict],
)
async def reset_sub_admin_password(
    sub_admin_id: PydanticObjectId,
    body: ResetPasswordRequest,
    actor: SuperAdmin,
):
    """Reset a sub-admin's password (super-admin only)."""
    await mgmt.reset_password(sub_admin_id, body.new_password, actor_id=actor.id)
    return APIResponse(data={"reset": str(sub_admin_id)})


@router.get(
    "/sub-admins/{sub_admin_id}/users", response_model=APIResponse[dict]
)
async def list_users_of_sub_admin(
    sub_admin_id: str,
    admin: SuperAdmin,
    page: int = 1,
    page_size: int = 50,
):
    rows, total = await mgmt.list_assigned_users(
        sub_admin_id, page=page, page_size=page_size
    )
    items = [
        {
            "id": str(u.id),
            "user_code": u.user_code,
            "email": u.email,
            "mobile": u.mobile,
            "full_name": u.full_name,
            "role": u.role.value,
            "status": u.status.value,
            "created_at": u.created_at,
        }
        for u in rows
    ]
    return APIResponse(
        data={
            "items": items,
            "meta": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": (total + page_size - 1) // page_size,
            },
        }
    )


# ── User assignment ──────────────────────────────────────────────────
@router.post("/users/{user_id}/assign", response_model=APIResponse[dict])
async def assign_user(
    user_id: str, payload: AssignUserRequest, admin: SuperAdmin
):
    target = await mgmt.reassign_user(user_id, payload.sub_admin_id, admin.id)
    return APIResponse(
        data={
            "id": str(target.id),
            "assigned_admin_id": (
                str(target.assigned_admin_id) if target.assigned_admin_id else None
            ),
        }
    )


@router.post("/users/bulk-assign", response_model=APIResponse[dict])
async def bulk_assign_users(payload: BulkAssignRequest, admin: SuperAdmin):
    result = await mgmt.bulk_reassign(
        payload.user_ids, payload.sub_admin_id, admin.id
    )
    return APIResponse(data=result)


# ── Settlements ──────────────────────────────────────────────────────
@router.get("/settlements", response_model=APIResponse[dict])
async def list_settlements(admin: SuperAdmin, week_start: date | None = None):
    if week_start is None:
        anchor = datetime.now(IST)
    else:
        anchor = datetime.combine(week_start, datetime.min.time(), tzinfo=IST)
    rows = await stl.list_settlements_for_week(anchor, actor_id=admin.id)
    period_start, period_end = stl.ist_week_bounds(anchor)
    items = [_ser_settlement(r, sa) for (r, sa) in rows]
    total_users = sum(r.user_count for (r, _) in rows)
    total_net = sum(
        (r.net_house_pnl_inr.to_decimal() for (r, _) in rows), start=Decimal("0")
    )
    total_share = sum(
        (r.sub_admin_share_inr.to_decimal() for (r, _) in rows), start=Decimal("0")
    )
    return APIResponse(
        data={
            "period_start": period_start,
            "period_end": period_end,
            "items": items,
            "totals": {
                "user_count": total_users,
                "net_house_pnl_inr": str(total_net),
                "sub_admin_share_inr": str(total_share),
            },
        }
    )


@router.get(
    "/settlements/sub-admin/{sub_admin_id}", response_model=APIResponse[dict]
)
async def history_for_sub_admin(
    sub_admin_id: str,
    admin: SuperAdmin,
    from_date: date | None = None,
    to_date: date | None = None,
):
    sa = await mgmt._get_sub_admin_or_404(sub_admin_id)
    rows = await stl.history_for_sub_admin(
        sub_admin_id, from_date=from_date, to_date=to_date
    )
    return APIResponse(
        data={
            "sub_admin": {
                "id": str(sa.id),
                "user_code": sa.user_code,
                "full_name": sa.full_name,
            },
            "items": [_ser_settlement(r, sa) for r in rows],
        }
    )


@router.post("/settlements/recompute", response_model=APIResponse[dict])
async def recompute_settlements(
    payload: RecomputeSettlementRequest, admin: SuperAdmin
):
    anchor = datetime.combine(payload.week_start, datetime.min.time(), tzinfo=IST)
    if payload.sub_admin_id:
        row, frozen = await stl.compute_settlement(
            payload.sub_admin_id, anchor, actor_id=admin.id
        )
        sa = await mgmt._get_sub_admin_or_404(payload.sub_admin_id)
        return APIResponse(
            data={
                "items": [_ser_settlement(row, sa)],
                "frozen_skipped": 1 if frozen else 0,
            }
        )

    results = await stl.compute_all_for_week(anchor, actor_id=admin.id)
    # Re-fetch sub-admin docs for naming
    sub_admins = await User.find({"role": "ADMIN"}).to_list()
    by_id = {sa.id: sa for sa in sub_admins}
    return APIResponse(
        data={
            "items": [
                _ser_settlement(row, by_id.get(row.sub_admin_id)) for (row, _) in results
            ],
            "frozen_skipped": sum(1 for (_, frozen) in results if frozen),
        }
    )


@router.post(
    "/settlements/{settlement_id}/finalize", response_model=APIResponse[SettlementDTO]
)
async def finalize_settlement(settlement_id: str, admin: SuperAdmin):
    row = await stl.finalize(settlement_id, admin.id)
    sa = await User.get(PydanticObjectId(row.sub_admin_id))
    return APIResponse(data=_ser_settlement(row, sa))


@router.post(
    "/settlements/{settlement_id}/mark-paid", response_model=APIResponse[SettlementDTO]
)
async def mark_paid_settlement(
    settlement_id: str, payload: MarkPaidRequest, admin: SuperAdmin
):
    row = await stl.mark_paid(settlement_id, admin.id, notes=payload.notes)
    sa = await User.get(PydanticObjectId(row.sub_admin_id))
    return APIResponse(data=_ser_settlement(row, sa))


# ── Sub-admin detail report ──────────────────────────────────────────
@router.get("/sub-admins/{sub_admin_id}/report", response_model=APIResponse[dict])
async def sub_admin_report(sub_admin_id: str, admin: SuperAdmin):
    """Aggregated overview of one sub-admin's pool.

    Returns: user count + active count, total deposits / withdrawals / brokerage
    across their pool, today / this-week / all-time realised PNL, today &
    week trade count, current open positions count + unrealised PNL, and
    the most recent 10 trades. Drives the super-admin's detail page.
    """
    from datetime import timedelta as _td
    from decimal import Decimal as _D

    from app.models.position import Position, PositionStatus
    from app.models.trade import Trade
    from app.models.transaction import (
        TransactionType,
        WalletTransaction,
    )
    from app.models.user import UserStatus
    from app.models.wallet import Wallet
    from app.services import market_data_service
    from app.utils.decimal_utils import to_decimal
    from app.utils.time_utils import now_utc

    sa = await mgmt._get_sub_admin_or_404(sub_admin_id)

    from app.core.dependencies import _NON_CLIENT_ROLES, _admin_pool_clause
    from app.models.user import UserRole as _UR

    # Resolve the trading-client pool comprehensively (directly-assigned +
    # whole broker subtree), broker/sub-broker LOGIN rows excluded. All
    # statuses are kept here so wallet / PNL / trade rollups still cover
    # closed users' history; the counts below split active vs non-closed.
    coll = User.get_motor_collection()
    clause = await _admin_pool_clause(sa.id)
    cursor = coll.find(
        {**clause, "role": {"$nin": _NON_CLIENT_ROLES}},
        {"_id": 1, "status": 1},
    )
    pool: list[PydanticObjectId] = []
    active_count = 0
    non_closed_count = 0
    async for doc in cursor:
        pool.append(doc["_id"])
        st = doc.get("status")
        if st == UserStatus.ACTIVE.value:
            active_count += 1
        if st != UserStatus.CLOSED.value:
            non_closed_count += 1
    # Broker / sub-broker login accounts under this admin, shown separately
    # from the client count (CLOSED excluded).
    broker_count = await coll.count_documents(
        {**clause, "role": _UR.BROKER.value, "status": {"$ne": UserStatus.CLOSED.value}}
    )

    if not pool:
        return APIResponse(
            data={
                "sub_admin": await _ser_sub_admin(sa),
                "user_count": 0,
                "active_user_count": 0,
                "broker_count": broker_count,
                "wallet": {
                    "available_balance": "0",
                    "used_margin": "0",
                    "credit_limit": "0",
                    "total_deposits": "0",
                    "total_withdrawals": "0",
                    "total_brokerage": "0",
                },
                "pnl": {
                    "today_realised": "0",
                    "week_realised": "0",
                    "all_time_realised": "0",
                    "open_unrealised": "0",
                },
                "trades": {
                    "today": 0,
                    "this_week": 0,
                    "all_time": 0,
                },
                "open_positions": 0,
                "recent_trades": [],
                "deposits_week": "0",
                "withdrawals_week": "0",
            }
        )

    user_q = {"user_id": {"$in": pool}}

    # IST week boundary (Mon 00:00 IST → now)
    now_utc_dt = now_utc()
    ist_now = now_utc_dt.astimezone(IST)
    today_ist_start = ist_now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_ist_start = today_ist_start - _td(days=ist_now.weekday())
    today_start = today_ist_start.astimezone(now_utc_dt.tzinfo)
    week_start = week_ist_start.astimezone(now_utc_dt.tzinfo)

    # Wallet rollup across the pool
    wallets = await Wallet.find(user_q).to_list()
    wallet_sum = {
        "available_balance": _D("0"),
        "used_margin": _D("0"),
        "credit_limit": _D("0"),
        "total_deposits": _D("0"),
        "total_withdrawals": _D("0"),
        "total_brokerage": _D("0"),
    }
    for w in wallets:
        wallet_sum["available_balance"] += to_decimal(w.available_balance)
        wallet_sum["used_margin"] += to_decimal(w.used_margin)
        wallet_sum["credit_limit"] += to_decimal(w.credit_limit)
        wallet_sum["total_deposits"] += to_decimal(w.total_deposits)
        wallet_sum["total_withdrawals"] += to_decimal(w.total_withdrawals)
        wallet_sum["total_brokerage"] += to_decimal(w.total_brokerage)

    # Realised PNL by window (positions closed in window). Reuses the
    # USD-quoted FX-conversion pattern from /admin/users/{id}/live-trade-stats.
    fallback_usd_inr = to_decimal(market_data_service.get_usd_inr_rate())

    def _is_usd(p) -> bool:
        return market_data_service.is_usd_quoted_segment(p.segment_type) or (
            p.instrument
            and market_data_service.is_usd_quoted_segment(p.instrument.segment)
        )

    def _realised_inr(p) -> _D:
        raw = to_decimal(p.realized_pnl)
        if not _is_usd(p):
            return raw
        rate = (
            to_decimal(p.open_usd_inr_rate)
            if p.open_usd_inr_rate is not None
            else fallback_usd_inr
        )
        return raw * rate

    async def _realised_in(window_start):
        rows = await Position.find(
            {
                **user_q,
                "status": PositionStatus.CLOSED.value,
                "closed_at": {"$gte": window_start},
            }
        ).to_list()
        return sum((_realised_inr(p) for p in rows), _D("0"))

    today_realised = await _realised_in(today_start)
    week_realised = await _realised_in(week_start)
    all_closed = await Position.find(
        {**user_q, "status": PositionStatus.CLOSED.value}
    ).to_list()
    all_time_realised = sum((_realised_inr(p) for p in all_closed), _D("0"))

    # Open unrealised — sum of stored unrealized_pnl on currently OPEN positions
    open_positions = await Position.find(
        {**user_q, "status": PositionStatus.OPEN.value}
    ).to_list()
    open_unrealised = _D("0")
    for p in open_positions:
        raw = to_decimal(p.unrealized_pnl)
        if _is_usd(p):
            raw *= fallback_usd_inr
        open_unrealised += raw

    # Trades
    today_trades_count = await Trade.find(
        {**user_q, "executed_at": {"$gte": today_start}}
    ).count()
    week_trades_count = await Trade.find(
        {**user_q, "executed_at": {"$gte": week_start}}
    ).count()
    all_time_trades_count = await Trade.find(user_q).count()
    recent_trades_rows = (
        await Trade.find(user_q).sort("-executed_at").limit(10).to_list()
    )

    # Per-row user_code map for the recent trades table
    trade_user_ids = list({t.user_id for t in recent_trades_rows})
    users_for_trades = (
        await User.find({"_id": {"$in": trade_user_ids}}).to_list()
        if trade_user_ids
        else []
    )
    code_map = {str(u.id): u.user_code for u in users_for_trades}

    # Weekly deposit / withdrawal flow (this IST week)
    dep_txns = await WalletTransaction.find(
        {
            **user_q,
            "transaction_type": TransactionType.DEPOSIT.value,
            "created_at": {"$gte": week_start},
        }
    ).to_list()
    wd_txns = await WalletTransaction.find(
        {
            **user_q,
            "transaction_type": TransactionType.WITHDRAWAL.value,
            "created_at": {"$gte": week_start},
        }
    ).to_list()
    dep_week = sum((abs(to_decimal(t.amount)) for t in dep_txns), _D("0"))
    wd_week = sum((abs(to_decimal(t.amount)) for t in wd_txns), _D("0"))

    return APIResponse(
        data={
            "sub_admin": await _ser_sub_admin(sa),
            "user_count": non_closed_count,
            "active_user_count": active_count,
            "broker_count": broker_count,
            "wallet": {k: str(v) for k, v in wallet_sum.items()},
            "pnl": {
                "today_realised": str(today_realised),
                "week_realised": str(week_realised),
                "all_time_realised": str(all_time_realised),
                "open_unrealised": str(open_unrealised),
            },
            "trades": {
                "today": today_trades_count,
                "this_week": week_trades_count,
                "all_time": all_time_trades_count,
            },
            "open_positions": len(open_positions),
            "deposits_week": str(dep_week),
            "withdrawals_week": str(wd_week),
            "recent_trades": [
                {
                    "id": str(t.id),
                    "user_id": str(t.user_id),
                    "user_code": code_map.get(str(t.user_id)),
                    "symbol": t.instrument.symbol,
                    "exchange": str(t.instrument.exchange),
                    "action": t.action.value,
                    "quantity": t.quantity,
                    "price": str(t.price),
                    "value": str(t.value),
                    "brokerage": str(t.brokerage),
                    "executed_at": t.executed_at,
                }
                for t in recent_trades_rows
            ],
        }
    )


# ── Hierarchy: every admin → broker → sub-broker → user ──────────────
@router.get("/hierarchy", response_model=APIResponse[dict])
async def platform_hierarchy(admin: CurrentAdmin, include_closed: bool = False):
    """Whole-platform tree for the super-admin "Hierarchy" tab.

    An ADMIN gets the same tab cut down to their own branch (client, 8 Dec
    2026): their own row, the brokers / sub-brokers whose root broker is
    theirs, and the users under them. Everyone else is dropped BEFORE any
    wallet or P&L is read, so nothing outside the branch leaves the server.
    Other roles (broker, sub-broker) get 403.

    Returns three FLAT lists (admins, brokers, users); the UI nests them.
    Every row carries its own wallet balance; user rows also carry P&L
    (all-time realised from CLOSED positions, today's realised, and open
    unrealised from OPEN positions — same sources as the sub-admin report).

    Ownership rules, matching ``_admin_pool_clause``:
      * a broker's parent is ``assigned_broker_id`` (None ⇒ top-level);
        its admin is the ROOT broker's ``assigned_admin_id`` (a transferred
        broker's subtree keeps stale ``assigned_admin_id`` values);
      * a user hangs off ``assigned_broker_id`` when set, otherwise the
        ``assigned_admin_id`` admin; None/None ⇒ super-admin's own pool.
    Read-only; no writes.
    """
    from app.core.dependencies import _NON_CLIENT_ROLES
    from app.models.position import Position, PositionStatus
    from app.models.user import UserStatus
    from app.utils.decimal_utils import to_decimal
    from app.utils.time_utils import now_utc

    if admin.role not in (UserRole.SUPER_ADMIN, UserRole.ADMIN):
        raise HTTPException(status_code=403, detail="Only admins can view the hierarchy.")

    coll = User.get_motor_collection()
    status_q = {} if include_closed else {"status": {"$ne": UserStatus.CLOSED.value}}
    proj = {
        "_id": 1, "user_code": 1, "full_name": 1, "email": 1, "mobile": 1,
        "role": 1, "status": 1, "is_demo": 1, "assigned_admin_id": 1,
        "assigned_broker_id": 1,
    }
    rows = [
        d
        async for d in coll.find(
            {**status_q, "role": {"$ne": UserRole.SUPER_ADMIN.value}}, proj
        )
    ]

    by_id = {d["_id"]: d for d in rows}
    admin_ids = {d["_id"] for d in rows if d.get("role") == UserRole.ADMIN.value}

    def _admin_of_broker(b: dict) -> PydanticObjectId | None:
        # Walk up to the root broker (cycle-guarded) and take ITS admin.
        seen: set = set()
        cur = b
        while cur.get("assigned_broker_id") and cur["_id"] not in seen:
            seen.add(cur["_id"])
            parent = by_id.get(cur["assigned_broker_id"])
            if parent is None or parent.get("role") != UserRole.BROKER.value:
                break
            cur = parent
        aid = cur.get("assigned_admin_id")
        return aid if aid in admin_ids else None

    broker_admin = {
        d["_id"]: _admin_of_broker(d)
        for d in rows
        if d.get("role") == UserRole.BROKER.value
    }

    def _user_owner(d: dict) -> tuple:
        """(broker_id, admin_id) a client hangs off — None when not resolvable."""
        bid = d.get("assigned_broker_id")
        if bid not in broker_admin:
            bid = None
        aid = broker_admin[bid] if bid else d.get("assigned_admin_id")
        return bid, (aid if aid in admin_ids else None)

    if admin.role == UserRole.ADMIN:
        # Own branch only: this admin, their brokers, their users.
        def _in_branch(d: dict) -> bool:
            role = d.get("role")
            if role == UserRole.ADMIN.value:
                return d["_id"] == admin.id
            if role == UserRole.BROKER.value:
                return broker_admin.get(d["_id"]) == admin.id
            return _user_owner(d)[1] == admin.id

        rows = [d for d in rows if _in_branch(d)]

    # Wallet balances for every row in one pass.
    ids = [d["_id"] for d in rows]
    wallets: dict = {}
    async for w in Wallet.get_motor_collection().find(
        {"user_id": {"$in": ids}},
        {"user_id": 1, "available_balance": 1, "used_margin": 1, "credit_limit": 1},
    ):
        wallets[w["user_id"]] = w

    # Every wallet a user holds, not just MAIN: the four trading wallets
    # (NSE/BSE, MCX, Crypto, Forex) and the Games wallet. Money blocked as
    # margin in open positions still belongs to the user, so each wallet
    # counts available + used margin. Games is kept separate so the page can
    # include or leave it out (the "Include games" checkbox).
    #
    # With multi-wallet on, margin is blocked on the SEGMENT wallets and MAIN
    # never trades, so MAIN counts its available balance only; with it off,
    # margin sits on MAIN instead. Either way each rupee is counted once.
    from app.models.games.wallet import GamesWallet
    from app.models.segment_wallet import SegmentWallet
    from app.services import wallet_router

    multi = wallet_router.enabled()
    trading_total: dict = {}
    for uid, w in wallets.items():
        main = to_decimal(w.get("available_balance") or 0)
        if not multi:
            main += to_decimal(w.get("used_margin") or 0)
        trading_total[uid] = main
    async for sw in SegmentWallet.get_motor_collection().find(
        {"user_id": {"$in": ids}}, {"user_id": 1, "available_balance": 1, "used_margin": 1}
    ):
        trading_total[sw["user_id"]] = (
            trading_total.get(sw["user_id"], Decimal(0))
            + to_decimal(sw.get("available_balance") or 0)
            + to_decimal(sw.get("used_margin") or 0)
        )
    games_total: dict = {}
    async for gw in GamesWallet.get_motor_collection().find(
        {"user_id": {"$in": ids}}, {"user_id": 1, "balance": 1, "used_margin": 1}
    ):
        games_total[gw["user_id"]] = to_decimal(gw.get("balance") or 0) + to_decimal(
            gw.get("used_margin") or 0
        )

    # P&L per user in one aggregation. INR throughout — FX conversion is a
    # no-op (see market_data_service.is_usd_quoted_segment).
    now = now_utc()
    ist_now = now.astimezone(IST)
    today_start = ist_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(
        now.tzinfo
    )
    closed = {"$eq": ["$status", PositionStatus.CLOSED.value]}
    is_open = {"$eq": ["$status", PositionStatus.OPEN.value]}
    client_ids = [d["_id"] for d in rows if d.get("role") not in _NON_CLIENT_ROLES]
    pnl: dict = {}
    if client_ids:
        pipeline = [
            {"$match": {"user_id": {"$in": client_ids}}},
            {
                "$group": {
                    "_id": "$user_id",
                    "realised": {"$sum": {"$cond": [closed, "$realized_pnl", 0]}},
                    "today": {
                        "$sum": {
                            "$cond": [
                                {"$and": [closed, {"$gte": ["$closed_at", today_start]}]},
                                "$realized_pnl",
                                0,
                            ]
                        }
                    },
                    "unrealised": {"$sum": {"$cond": [is_open, "$unrealized_pnl", 0]}},
                    "open_positions": {"$sum": {"$cond": [is_open, 1, 0]}},
                }
            },
        ]
        async for g in Position.get_motor_collection().aggregate(pipeline):
            pnl[g["_id"]] = g

    def _m(v) -> str:
        return str(to_decimal(v if v is not None else 0))

    def _base(d: dict) -> dict:
        w = wallets.get(d["_id"], {})
        return {
            "id": str(d["_id"]),
            "user_code": d.get("user_code"),
            "full_name": d.get("full_name"),
            "email": d.get("email"),
            "mobile": d.get("mobile"),
            "status": d.get("status"),
            "is_demo": bool(d.get("is_demo")),
            "wallet_balance": _m(w.get("available_balance")),
            # Main + NSE/BSE + MCX + Crypto + Forex, incl. blocked margin.
            "wallet_trading": _m(trading_total.get(d["_id"])),
            # Games wallet, separately (the page adds it when "Include games").
            "wallet_games": _m(games_total.get(d["_id"])),
            "used_margin": _m(w.get("used_margin")),
            "credit_limit": _m(w.get("credit_limit")),
        }

    # An admin's NET = their wallets − what the super admin took from their
    # security (brokerage share, games) — the figure their own My Wallet shows,
    # so the super admin no longer sees a bigger number for the same admin
    # (JKM, 3 Dec: 85,880.50 here vs 13,095.91 on his page). Display only.
    admins: list[dict] = []
    brokers: list[dict] = []
    users: list[dict] = []
    for d in rows:
        role = d.get("role")
        if role == UserRole.ADMIN.value:
            consumed = await admin_security_service.consumed_for_display(d["_id"])
            admins.append({**_base(d), "security_consumed": _m(consumed)})
        elif role == UserRole.BROKER.value:
            parent = d.get("assigned_broker_id")
            aid = broker_admin[d["_id"]]
            brokers.append(
                {
                    **_base(d),
                    "parent_broker_id": str(parent) if parent in broker_admin else None,
                    "admin_id": str(aid) if aid else None,
                }
            )
        else:
            bid, aid = _user_owner(d)
            p = pnl.get(d["_id"], {})
            realised = to_decimal(p.get("realised") or 0)
            unrealised = to_decimal(p.get("unrealised") or 0)
            users.append(
                {
                    **_base(d),
                    "role": role,
                    "broker_id": str(bid) if bid else None,
                    "admin_id": str(aid) if aid else None,
                    "realised_pnl": str(realised),
                    "today_pnl": _m(p.get("today")),
                    "unrealised_pnl": str(unrealised),
                    "net_pnl": str(realised + unrealised),
                    "open_positions": int(p.get("open_positions") or 0),
                }
            )

    return APIResponse(
        data={"admins": admins, "brokers": brokers, "users": users, "generated_at": now}
    )


# ── Login As sub-admin (impersonate) ─────────────────────────────────
@router.post(
    "/sub-admins/{sub_admin_id}/impersonate", response_model=APIResponse[dict]
)
async def impersonate_sub_admin(sub_admin_id: str, admin: SuperAdmin):
    """Mint admin-side tokens for the target sub-admin.

    Super-admin only. Returns an `admin` token pair shaped like the
    `/admin/auth/login` response so the frontend can drop them straight
    into its admin auth store and load the sub-admin's dashboard.
    Audited as `IMPERSONATE` with `kind: SUB_ADMIN` in metadata.
    """
    from app.core.config import settings as cfg
    from app.core.redis_client import cache_set
    from app.core.security import (
        create_access_token,
        create_refresh_token,
        refresh_jti_key,
        session_key,
    )
    from app.models.audit_log import AuditAction
    from app.services.audit_service import log_event

    target = await mgmt._get_sub_admin_or_404(sub_admin_id)

    access = create_access_token(
        user_id=str(target.id),
        role=target.role.value,
        extra={"impersonator": str(admin.id), "ver": int(target.token_version or 0)},
    )
    refresh, jti = create_refresh_token(
        user_id=str(target.id), role=target.role.value
    )
    await cache_set(
        refresh_jti_key(str(target.id), jti),
        {
            "user_id": str(target.id),
            "audience": "admin",
            "impersonator": str(admin.id),
        },
        ttl_sec=cfg.JWT_REFRESH_TTL_DAYS * 86400,
    )
    await cache_set(
        session_key(str(target.id), jti),
        {"audience": "admin", "impersonator": str(admin.id)},
        ttl_sec=cfg.JWT_REFRESH_TTL_DAYS * 86400,
    )

    await log_event(
        action=AuditAction.IMPERSONATE,
        entity_type="User",
        entity_id=target.id,
        actor_id=admin.id,
        target_user_id=target.id,
        metadata={"as_role": target.role.value, "kind": "SUB_ADMIN"},
    )

    # Picks the FIRST canonical origin if CORS_ADMIN_ORIGIN holds a
    # comma-separated list (same approach as user-side impersonate).
    admin_origin = (cfg.CORS_ADMIN_ORIGIN or "").split(",")[0].strip()

    return APIResponse(
        data={
            "access_token": access,
            "refresh_token": refresh,
            "expires_in": cfg.JWT_ACCESS_TTL_MIN * 60,
            "admin": {
                "id": str(target.id),
                "user_code": target.user_code,
                "email": target.email,
                "full_name": target.full_name,
                "role": target.role.value,
                "admin_permissions": (
                    target.admin_permissions.model_dump()
                    if target.admin_permissions is not None
                    else None
                ),
                "pnl_share_pct": (
                    str(target.pnl_share_pct)
                    if target.pnl_share_pct is not None
                    else None
                ),
            },
            "admin_app_url": admin_origin,
        }
    )
