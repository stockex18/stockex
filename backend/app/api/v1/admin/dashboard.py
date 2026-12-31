"""Admin dashboard summary endpoint."""

from __future__ import annotations

import logging
import re
from datetime import timedelta

from fastapi import APIRouter

from app.core.database import healthcheck as db_health
from app.core.dependencies import CurrentAdmin, scoped_user_filter, scoped_user_ids
from app.core.redis_client import healthcheck as redis_health
from app.models.holding import Holding
from app.models.order import Order, OrderStatus
from app.models.position import Position, PositionStatus
from app.models.trade import Trade
from app.models.transaction import (
    DepositRequest,
    DepositStatus,
    TransactionType,
    WalletTransaction,
    WithdrawalRequest,
    WithdrawalStatus,
)
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet
from app.schemas.common import APIResponse
from app.utils.time_utils import now_utc, start_of_day_ist

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dashboard", tags=["admin-dashboard"])


#: Wallet entries that move a trade's brokerage between the nodes above the
#: client. Signed as stored: + received, − passed on.
_BROKERAGE_EARN_TYPES = [
    TransactionType.ADMIN_BOOK_BROKERAGE.value,
    TransactionType.SA_BROKERAGE_SHARE.value,
    TransactionType.BROKER_CASCADE_BROKERAGE.value,
    TransactionType.PATTI_BROKERAGE.value,
]


async def _brokerage_earned(admin_id, since) -> float:
    """Net brokerage that reached this admin's own wallet since `since`."""
    pipeline = [
        {
            "$match": {
                "user_id": admin_id,
                "transaction_type": {"$in": _BROKERAGE_EARN_TYPES},
                "created_at": {"$gte": since},
            }
        },
        {"$group": {"_id": None, "total": {"$sum": {"$toDecimal": "$amount"}}}},
    ]
    async for row in WalletTransaction.get_motor_collection().aggregate(pipeline):
        total = row.get("total")
        return float(str(total.to_decimal() if hasattr(total, "to_decimal") else total or 0))
    return 0.0


async def _safe(coro, default):
    """Run an awaitable; on failure log and return `default` so a single bad
    query doesn't blank the whole admin dashboard."""
    try:
        return await coro
    except Exception:
        logger.exception("admin_dashboard_query_failed")
        return default


@router.get("/stats", response_model=APIResponse[dict])
async def stats(admin: CurrentAdmin):
    today_start = now_utc() - timedelta(hours=24)

    # Both admins are scoped to their own pool (super-admin → unassigned users,
    # sub-admin → users assigned to them). Platform-wide totals across pools
    # live on /api/v1/admin/management/settlements.
    scope = await scoped_user_ids(admin)

    # Demo signups in this pool — counted SEPARATELY from real users. Their
    # balance/trades are virtual, so they NEVER enter the money / P&L / trading
    # stats (scoped_user_ids already excludes is_demo). This is a pure head-count
    # of the demo accounts sitting under this admin / broker (by their picked
    # broker), shown as its own card so the operator can see demo interest
    # without polluting real numbers.
    _pool = await scoped_user_filter(admin)
    demo_users = await _safe(
        User.find(
            {
                **_pool,
                "role": {
                    "$nin": [
                        UserRole.SUPER_ADMIN.value,
                        UserRole.ADMIN.value,
                        UserRole.BROKER.value,
                    ]
                },
                "is_demo": True,
                "status": {"$ne": UserStatus.CLOSED.value},
            }
        ).count(),
        0,
    )

    if not scope:
        return APIResponse(
            data={
                "users": {"total": 0, "active_today": 0, "demo": demo_users},
                "money": {"wallet_balance_total": 0.0, "margin_used_total": 0.0},
                "trading": {
                    "open_positions": 0,
                    "pending_orders": 0,
                    "trades_today": 0,
                    "today_volume": 0.0,
                    "today_revenue": 0.0,
                    "today_earnings": round(
                        await _safe(_brokerage_earned(admin.id, start_of_day_ist()), 0.0), 2
                    ),
                    "holdings_count": 0,
                },
                "approvals": {"pending_deposits": 0, "pending_withdrawals": 0},
                "system": {
                    "db": await _safe(db_health(), False),
                    "redis": await _safe(redis_health(), False),
                },
            }
        )
    user_id_filter: dict = {"user_id": {"$in": scope}}
    user_pk_filter: dict = {"_id": {"$in": scope}}

    # Count only REAL trading users — match the /admin/users list exactly:
    # exclude admin-tier roles (super-admin / admin / broker) and demo accounts
    # (is_demo flag + @demo.local email). Without this the card counted demos +
    # admins + brokers ("All roles" = 101) while the Users page showed 20.
    real_user_filter: dict = {
        "role": {
            "$nin": [
                UserRole.SUPER_ADMIN.value,
                UserRole.ADMIN.value,
                UserRole.BROKER.value,
            ]
        },
        "is_demo": {"$ne": True},
        "email": {"$not": re.compile(r"@demo\.local$", re.IGNORECASE)},
    }
    total_users = await _safe(
        User.find(
            {
                **user_pk_filter,
                **real_user_filter,
                "status": {"$ne": UserStatus.CLOSED.value},
            }
        ).count(),
        0,
    )
    active_users_today = await _safe(
        # Raw `$gte` because Beanie's typed comparison rejects nullable fields.
        User.find(
            {**user_pk_filter, **real_user_filter, "last_login_at": {"$gte": today_start}}
        ).count(),
        0,
    )
    pending_deposits = await _safe(
        DepositRequest.find(
            {"status": DepositStatus.PENDING.value, **user_id_filter}
        ).count(),
        0,
    )
    pending_withdrawals = await _safe(
        WithdrawalRequest.find(
            {"status": WithdrawalStatus.PENDING.value, **user_id_filter}
        ).count(),
        0,
    )
    open_positions = await _safe(
        Position.find(
            {"status": PositionStatus.OPEN.value, **user_id_filter}
        ).count(),
        0,
    )
    # Beanie's chained `.in_()` on enum fields is unreliable — use raw `$in`.
    pending_orders = await _safe(
        Order.find(
            {
                "status": {
                    "$in": [
                        OrderStatus.OPEN.value,
                        OrderStatus.PENDING.value,
                        OrderStatus.PARTIAL.value,
                    ]
                },
                **user_id_filter,
            }
        ).count(),
        0,
    )
    # "Today" is the IST trading day, from 00:00 IST. It used to be the last 24
    # hours, so at 12:45 on 31 Dec a broker's card still carried 129 of
    # 30 Dec's fills and read 20.2 Cr turnover for a 3.0 Cr day.
    day_start = start_of_day_ist()
    trade_q: dict = {"executed_at": {"$gte": day_start}, **user_id_filter}
    trades_today = await _safe(Trade.find(trade_q).to_list(), [])
    today_volume = sum(float(str(t.value)) for t in trades_today)
    # What the pool's clients paid. The super admin, the admin and the broker
    # split it, so it is not anyone's income on its own.
    today_revenue = sum(float(str(t.brokerage)) for t in trades_today)
    # THIS admin's own share of that brokerage: the signed brokerage entries on
    # their own wallet today (+ booked / received, − passed up or down). A
    # broker on 1,200 of 2,000 per Cr gets 60 %, not the whole 2,000.
    today_earnings = await _safe(_brokerage_earned(admin.id, day_start), 0.0)

    wallets = await _safe(Wallet.find(user_id_filter).to_list(), [])
    total_balance = sum(float(str(w.available_balance)) for w in wallets)
    total_margin = sum(float(str(w.used_margin)) for w in wallets)

    holdings = await _safe(Holding.find(user_id_filter).to_list(), [])
    holdings_count = len(holdings)

    return APIResponse(
        data={
            "users": {
                "total": total_users,
                "active_today": active_users_today,
                "demo": demo_users,
            },
            "money": {
                "wallet_balance_total": round(total_balance, 2),
                "margin_used_total": round(total_margin, 2),
            },
            "trading": {
                "open_positions": open_positions,
                "pending_orders": pending_orders,
                "trades_today": len(trades_today),
                "today_volume": round(today_volume, 2),
                "today_revenue": round(today_revenue, 2),
                "today_earnings": round(today_earnings, 2),
                "holdings_count": holdings_count,
            },
            "approvals": {
                "pending_deposits": pending_deposits,
                "pending_withdrawals": pending_withdrawals,
            },
            "system": {
                "db": await _safe(db_health(), False),
                "redis": await _safe(redis_health(), False),
            },
        }
    )


@router.get("/risk-alerts", response_model=APIResponse[list])
async def risk_alerts(admin: CurrentAdmin):
    """High-MTM-loss users + heavy concentration."""
    rows = []
    scope = await scoped_user_ids(admin)
    if not scope:
        return APIResponse(data=[])
    positions = await Position.find(
        {"status": PositionStatus.OPEN.value, "user_id": {"$in": scope}}
    ).to_list()
    by_user: dict[str, dict] = {}
    for p in positions:
        agg = by_user.setdefault(
            str(p.user_id),
            {"user_id": str(p.user_id), "open_positions": 0, "unrealized_pnl": 0.0, "margin_used": 0.0},
        )
        agg["open_positions"] += 1
        agg["unrealized_pnl"] += float(str(p.unrealized_pnl))
        agg["margin_used"] += float(str(p.margin_used))
    for entry in by_user.values():
        if entry["margin_used"] > 0 and entry["unrealized_pnl"] < 0:
            ratio = abs(entry["unrealized_pnl"]) / max(1, entry["margin_used"])
            if ratio > 0.5:
                level = "DANGER"
            elif ratio > 0.25:
                level = "WARNING"
            else:
                continue
            entry["mtm_ratio_pct"] = round(ratio * 100, 1)
            entry["level"] = level
            rows.append(entry)
    rows.sort(key=lambda r: -r["mtm_ratio_pct"])
    return APIResponse(data=rows)
