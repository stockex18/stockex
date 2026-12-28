"""Trade match alerts — different clients trading the same contract at about
the same time and size. Super-admin only, report-only.

See `app.services.trade_match_service` for the rules.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from beanie import PydanticObjectId
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.core.dependencies import SuperAdmin
from app.models.audit_log import AuditAction
from app.models.trade_match import MatchSeverity, MatchStatus, TradeMatchAlert
from app.schemas.common import APIResponse
from app.services import trade_match_service as svc
from app.services.audit_service import log_event
from app.utils.time_utils import now_ist, now_utc

router = APIRouter(prefix="/trade-matches", tags=["admin-trade-matches"])


def _ist_day_start(d: str) -> datetime:
    return datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=now_ist().tzinfo)


def _filter(
    date_from: str | None,
    date_to: str | None,
    severity: str | None,
    status: str | None,
    q: str | None,
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    """(filter without status/severity for the counts, full filter, from, to)."""
    today = now_ist().date().isoformat()
    d_from = date_from or today
    d_to = date_to or date_from or today
    try:
        start = _ist_day_start(d_from)
        end = _ist_day_start(d_to) + timedelta(days=1)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD") from e
    base: dict[str, Any] = {"first_at": {"$gte": start, "$lt": end}}
    if q and q.strip():
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        base["$or"] = [
            {"symbol": rx},
            {"user_codes": rx},
            {"legs.user_name": rx},
            {"legs.owner_name": rx},
        ]
    full = dict(base)
    if severity:
        sev = severity.upper()
        if sev not in {s.value for s in MatchSeverity}:
            raise HTTPException(status_code=400, detail="Unknown severity")
        full["severity"] = sev
    if status:
        st = status.upper()
        if st not in svc.STATUSES:
            raise HTTPException(status_code=400, detail="Unknown status")
        full["status"] = st
    return base, full, d_from, d_to


@router.get("", response_model=APIResponse[dict])
async def list_matches(
    admin: SuperAdmin,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    severity: str | None = Query(default=None, description="HIGH / MEDIUM"),
    status: str | None = Query(default=None, description="NEW / REVIEWED / DISMISSED"),
    q: str | None = Query(default=None, description="symbol, client code / name, broker"),
    limit: int = Query(default=100, ge=1, le=500),
    skip: int = Query(default=0, ge=0),
):
    """Alerts newest first, plus counts per severity and status for the range."""
    base, full, d_from, d_to = _filter(date_from, date_to, severity, status, q)
    counts: dict[str, int] = {
        **{s.value: 0 for s in MatchSeverity},
        **{s.value: 0 for s in MatchStatus},
        "ALL": 0,
    }
    coll = TradeMatchAlert.get_motor_collection()
    async for g in coll.aggregate(
        [{"$match": base}, {"$group": {"_id": {"sev": "$severity", "st": "$status"}, "n": {"$sum": 1}}}]
    ):
        n = int(g["n"])
        counts[str(g["_id"]["sev"])] = counts.get(str(g["_id"]["sev"]), 0) + n
        counts[str(g["_id"]["st"])] = counts.get(str(g["_id"]["st"]), 0) + n
        counts["ALL"] += n
    total = await TradeMatchAlert.find(full).count()
    rows = await TradeMatchAlert.find(full).sort("-first_at").skip(skip).limit(limit).to_list()
    return APIResponse(
        data={
            "range": {"from": d_from, "to": d_to},
            "counts": counts,
            "total": total,
            "rows": [svc.serialize(r) for r in rows],
        }
    )


@router.get("/count", response_model=APIResponse[dict])
async def new_count(
    admin: SuperAdmin,
    since: datetime | None = Query(default=None, description="count alerts made after this time"),
):
    """For the menu badge: NEW alerts made since the admin last opened the page
    (default: today, IST)."""
    if since is None:
        since = _ist_day_start(now_ist().date().isoformat())
    n = await TradeMatchAlert.find(
        {"status": MatchStatus.NEW.value, "created_at": {"$gt": since}}
    ).count()
    return APIResponse(data={"count": n})


@router.get("/rules", response_model=APIResponse[dict])
async def get_rules(admin: SuperAdmin):
    return APIResponse(data=await svc.get_rules())


@router.put("/rules", response_model=APIResponse[dict])
async def put_rules(payload: dict, admin: SuperAdmin):
    before = await svc.get_rules()
    after = await svc.save_rules(payload)
    await log_event(
        action=AuditAction.SETTING_CHANGE,
        entity_type="TradeMatchRules",
        entity_id=svc.RULES_KEY,
        actor_id=admin.id,
        old_values=before,
        new_values=after,
    )
    return APIResponse(data=after)


@router.patch("/{alert_id}", response_model=APIResponse[dict])
async def review(alert_id: str, payload: dict, admin: SuperAdmin):
    """Mark an alert REVIEWED / DISMISSED / NEW and keep a note on it."""
    try:
        al = await TradeMatchAlert.get(PydanticObjectId(alert_id))
    except Exception:  # noqa: BLE001 — a malformed id is just "not found"
        al = None
    if al is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    if "status" in payload:
        st = str(payload["status"] or "").upper()
        if st not in svc.STATUSES:
            raise HTTPException(status_code=400, detail="Unknown status")
        al.status = MatchStatus(st)
        if st == MatchStatus.NEW.value:
            al.reviewed_by = None
            al.reviewed_at = None
        else:
            al.reviewed_by = admin.full_name or admin.user_code or ""
            al.reviewed_at = now_utc()
    if "note" in payload:
        note = str(payload["note"] or "").strip()
        al.note = note[:1000] or None
    await al.save()
    return APIResponse(data=svc.serialize(al))


@router.get("/export")
async def export_excel(
    admin: SuperAdmin,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
):
    _, full, d_from, d_to = _filter(date_from, date_to, severity, status, q)
    rows = await TradeMatchAlert.find(full).sort("-first_at").limit(5000).to_list()
    data = svc.render_excel(rows)
    name = f"trade-matches_{d_from}_to_{d_to}.xlsx"
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )
