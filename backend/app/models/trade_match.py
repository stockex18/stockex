"""Trade match alert: trades by DIFFERENT clients on the same contract, close
together in time and of similar size.

Added at the client's request (Dec 2026): "a system that continuously checks
all trades to detect when different clients' trades match on parameters such
as the same time, the same instrument ... and reports them to the super
admin." Report-only: nothing here blocks, flags or changes an account.

One alert holds every client caught together (two or more). The rules it was
judged under (window, quantity tolerance) are kept on the row, so a row stays
explainable after the super admin changes the settings.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from beanie import PydanticObjectId
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING, IndexModel

from app.models._base import StrEnum, TimestampMixin
from app.models._types import Money
from app.utils.time_utils import now_utc


class MatchSeverity(StrEnum):
    #: Clients on OPPOSITE sides (one bought, another sold) — one account's
    #: loss can be another's gain, with the house carrying a shortfall.
    HIGH = "HIGH"
    #: All on the SAME side — copy / mirror trading.
    MEDIUM = "MEDIUM"


class MatchStatus(StrEnum):
    NEW = "NEW"
    REVIEWED = "REVIEWED"
    DISMISSED = "DISMISSED"


class MatchLeg(BaseModel):
    """One client's trade inside an alert."""

    trade_id: PydanticObjectId
    trade_number: str = ""
    order_id: PydanticObjectId | None = None
    user_id: PydanticObjectId
    user_code: str = ""
    user_name: str = ""
    #: Who the client sits under: "Broker" / "Sub-broker" / "Admin" / "Direct".
    owner_kind: str = ""
    owner_name: str = ""
    action: str  # BUY / SELL
    quantity: float = 0
    price: Money | None = None
    executed_at: datetime


class TradeMatchAlert(TimestampMixin):
    token: str
    symbol: str
    exchange: str = ""
    segment: str = ""

    severity: MatchSeverity
    legs: list[MatchLeg] = Field(default_factory=list)
    #: For search and the per-client filter without unwinding `legs`.
    user_ids: list[PydanticObjectId] = Field(default_factory=list)
    user_codes: list[str] = Field(default_factory=list)
    client_count: int = 0

    #: Earliest and latest leg, and the gap between them in seconds.
    first_at: datetime
    last_at: datetime
    span_sec: float = 0

    # The rules in force when this alert was raised.
    window_sec: int = 60
    qty_tolerance_pct: float = 10.0

    status: MatchStatus = MatchStatus.NEW
    note: str | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None

    #: Kept a year, like the audit log.
    expires_at: datetime = Field(default_factory=lambda: now_utc() + timedelta(days=365))

    class Settings:
        name = "trade_match_alerts"
        indexes = [
            IndexModel([("first_at", DESCENDING)]),
            IndexModel([("status", ASCENDING), ("first_at", DESCENDING)]),
            IndexModel([("severity", ASCENDING), ("first_at", DESCENDING)]),
            IndexModel([("user_ids", ASCENDING), ("first_at", DESCENDING)]),
            IndexModel([("legs.trade_id", ASCENDING)]),
            IndexModel([("token", ASCENDING), ("first_at", DESCENDING)]),
            IndexModel([("created_at", DESCENDING)]),
            IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0),
        ]
