"""Netting Segment + Risk Management models.

Replaces the old `segment_settings` family. Built from the bharat_indian_funded
admin panel as the reference, adapted for FastAPI + Beanie.

Hierarchy:
    NettingSegment (one row per segment, e.g. NSE_EQ, NSE_FUT, FOREX, ...)
        ↓
    NettingScriptOverride (per-symbol override within a segment; null = inherit)
        ↓
    UserSegmentOverride (per-user override; null = inherit)

Plus:
    RiskSettings        — global default risk controls
    UserRiskSettings    — per-user risk overrides (null = inherit)
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from beanie import Indexed, PydanticObjectId
from pydantic import BaseModel, Field, field_validator
from pymongo import ASCENDING, IndexModel

from app.models._base import TimestampMixin


# ── Risk Management ────────────────────────────────────────────────
class RiskSettingsBase(BaseModel):
    """Per-user override layer — every field nullable, missing = inherit
    global default. Five knobs total:

      • stopOutWarningPercent — notify user when (-total_pnl) / balance
        crosses this %. Balance = available + used_margin + credit_limit.
      • stopOutPercent        — force-close ALL open positions when the
        same ratio crosses this %.
      • exitOnlyMode          — when True, validator rejects every order
        that would open / increase a position; closing trades pass.
      • profitTradeHoldMinSeconds — minimum seconds a winning trade must
        be held before a user-initiated close is allowed.
      • lossTradeHoldMinSeconds   — same, for losing trades.

    Removed by simplification request: ledgerBalanceClose, marginCallLevel
    (old equity/used-margin formula), stopOutLevel (old formula),
    blockLimitAboveBelowHighLow, blockLimitBetweenHighLow.
    """

    stopOutWarningPercent: float | None = None  # % of balance
    stopOutPercent: float | None = None  # % of balance
    exitOnlyMode: bool | None = None
    profitTradeHoldMinSeconds: int | None = None
    lossTradeHoldMinSeconds: int | None = None


class RiskSettingsRequired(BaseModel):
    """Global default — all required, sane fallbacks. Pair with
    RiskSettingsBase via inheritance below."""

    # 0 here means "feature off" — no warning is sent regardless of P&L.
    # Same for the stop-out: 0 disables the auto-flatten.
    stopOutWarningPercent: float = 0.0
    stopOutPercent: float = 0.0
    exitOnlyMode: bool = False
    profitTradeHoldMinSeconds: int = 0
    lossTradeHoldMinSeconds: int = 0


class RiskSettings(TimestampMixin, RiskSettingsRequired):
    type: Indexed(str, unique=True) = "global"  # type: ignore[valid-type]

    class Settings:
        name = "risk_settings"
        indexes = [IndexModel([("type", ASCENDING)], unique=True)]


class UserRiskSettings(TimestampMixin, RiskSettingsBase):
    user_id: PydanticObjectId

    class Settings:
        name = "user_risk_settings"
        indexes = [IndexModel([("user_id", ASCENDING)], unique=True)]


class SubAdminRiskSettings(TimestampMixin, RiskSettingsBase):
    """Per-sub-admin "global default" risk knobs.

    Layered between the platform `RiskSettings` (super-admin's global) and
    `UserRiskSettings` (per-user override). Each sub-admin gets at most
    one row keyed by their user `_id`. Null fields inherit from the
    platform global; populated fields override it for every user assigned
    to this sub-admin (unless that user has their own override).
    """

    sub_admin_id: PydanticObjectId

    class Settings:
        name = "sub_admin_risk_settings"
        indexes = [IndexModel([("sub_admin_id", ASCENDING)], unique=True)]


class SuperAdminRiskSettings(TimestampMixin, RiskSettingsBase):
    """Super-admin's pool-default risk knobs.

    Symmetric to SubAdminRiskSettings but for the super-admin's pool
    (users with `assigned_admin_id is None`). Decouples super-admin's
    pool risk settings from the platform-wide `RiskSettings` defaults so
    super-admin's edits no longer cascade into admin / broker pools.
    """

    super_admin_id: PydanticObjectId

    class Settings:
        name = "super_admin_risk_settings"
        indexes = [IndexModel([("super_admin_id", ASCENDING)], unique=True)]


class BrokerRiskSettings(TimestampMixin, RiskSettingsBase):
    """Per-broker "pool default" risk knobs.

    Layered between platform RiskSettings and UserRiskSettings for users
    in a broker's pool. Sub-broker chains do NOT cascade — each broker's
    risk settings are independent of their parent broker.
    """

    broker_id: PydanticObjectId

    class Settings:
        name = "broker_risk_settings"
        indexes = [IndexModel([("broker_id", ASCENDING)], unique=True)]


class WalletKindRiskSettings(TimestampMixin, RiskSettingsBase):
    """Per trading-wallet risk override (multi-wallet).

    `kind` is one of the SegmentWallet kinds (NSE_BSE / MCX / CRYPTO / FOREX).
    Every field nullable — a null field inherits the user's *effective* risk
    (global → pool → per-user). Applied as the HIGHEST-priority overlay in
    ``get_effective_risk(user_id, wallet_kind=...)`` so an admin can run, e.g.,
    Crypto at a 70 % stop-out while NSE stays at 90 %. When no row exists for a
    kind, behaviour is byte-identical to the single-risk system.
    """

    kind: str

    class Settings:
        name = "wallet_kind_risk_settings"
        indexes = [IndexModel([("kind", ASCENDING)], unique=True)]


# ── Netting Segment matrix ─────────────────────────────────────────
SEGMENT_CODES = [
    "NSE_EQ", "NSE_STK_FUT", "NSE_IDX_FUT", "NSE_STK_OPT", "NSE_IDX_OPT",
    "BSE_EQ", "BSE_FUT", "BSE_OPT",
    "MCX_FUT", "MCX_OPT",
    "FOREX", "STOCKS",
    "INDICES", "COMMODITIES",
    "CRYPTO", "CRYPTO_OPT",
]


class NettingFieldsBase(BaseModel):
    """All editable fields, all nullable for override layers."""

    # Legacy-data tolerance: older rows stored enum strings in UPPERCASE
    # (e.g. commissionType "PER_LOT", chargeOn "BOTH"). The Literal fields now
    # only accept lowercase, so those rows fail to load and crash any read that
    # touches them (the fixed-brokerage 500). Normalise to lowercase BEFORE
    # validation so both legacy and new data load cleanly.
    @field_validator(
        "commissionType", "chargeOn", "spreadType", "swapType", "premiumType", "premiumOn",
        "marginCalcMode", "optionBuyMarginCalcMode", "optionSellMarginCalcMode",
        mode="before", check_fields=False,
    )
    @classmethod
    def _normalise_enum_case(cls, v):
        return v.lower() if isinstance(v, str) else v

    # Lot
    minLots: float | None = None
    orderLots: float | None = None
    maxLots: float | None = None
    maxExchangeLots: float | None = None
    # Per-side LOT limits for INDEX OPTIONS only — lets the super-admin set
    # different lot limits for option BUY vs SELL (spec: split Index Option into
    # Buy/Sell ONLY for the Lot category). NULL = inherit the segment-wide lot
    # value above. The resolver picks these by the order's option side.
    optionBuyMinLots: float | None = None
    optionBuyOrderLots: float | None = None
    optionBuyMaxLots: float | None = None
    optionBuyMaxExchangeLots: float | None = None
    optionSellMinLots: float | None = None
    optionSellOrderLots: float | None = None
    optionSellMaxLots: float | None = None
    optionSellMaxExchangeLots: float | None = None
    # Quantity
    minQty: float | None = None
    perOrderQty: float | None = None
    maxQtyPerScript: float | None = None
    # Value
    maxValue: float | None = None
    # Fixed Margin
    marginCalcMode: Literal["fixed", "times", "percent"] | None = None
    # Per-side margin mode for option Buy and Sell. NULL means "inherit
    # from the segment-level marginCalcMode above". When set, this mode
    # overrides for that side only — lets admin run, e.g., option BUY
    # in Fixed (flat 🪙/lot) while option SELL is in Times (multiplier).
    optionBuyMarginCalcMode: Literal["fixed", "times", "percent"] | None = None
    optionSellMarginCalcMode: Literal["fixed", "times", "percent", "strike_pct"] | None = None
    intradayMargin: float | None = None
    overnightMargin: float | None = None
    optionBuyIntraday: float | None = None
    optionBuyOvernight: float | None = None
    optionSellIntraday: float | None = None
    optionSellOvernight: float | None = None
    # Options — single % cap that applies to BOTH buy and sell side.
    # Replaces the old `buyingStrikeFarPercent` / `sellingStrikeFarPercent`
    # pair (admin spec: one column for option segments). Also drives the
    # option-chain dialog — strikes outside ±strikeFarPercent of the spot
    # are hidden from the table.
    strikeFarPercent: float | None = None
    # Brokerage
    commissionType: Literal["per_lot", "per_crore"] | None = None
    commission: float | None = None
    optionBuyCommission: float | None = None
    optionSellCommission: float | None = None
    chargeOn: Literal["open", "close", "both"] | None = None
    # Limit away — the old "Max % away from market" band was removed
    # (operator: it blocked every order near the market). What remains:
    blockInsideDayRange: bool | None = None
    # Spread
    spreadType: Literal["fixed", "floating"] | None = None
    spreadPips: float | None = None
    swapType: Literal["points", "percentage"] | None = None
    swapLong: float | None = None
    swapShort: float | None = None
    swapTime: str | None = None  # HH:MM IST
    # Carry-forward (overnight) charge: % of position notional debited when an
    # open position is carried past the segment's close into the next day
    # (charged once, at the intraday→carry rollover). 0 / None = no charge.
    carryForwardChargePercent: float | None = None
    # Overnight PREMIUM (super admin only; crypto rows for now): taken once a
    # day at `premiumTime` (IST) from every position still open then and opened
    # before it. "percentage" = % of the position's value, "fixed" = ₹ per unit
    # held; `premiumOn` = buy (long) / sell (short) / both. Paid to the super
    # admin. See services/premium_charge_service.py.
    premiumType: Literal["percentage", "fixed"] | None = None
    premiumCharge: float | None = None
    premiumOn: Literal["buy", "sell", "both"] | None = None
    premiumTime: str | None = None  # HH:MM IST
    # Block
    isActive: bool | None = None
    tradingEnabled: bool | None = None
    # Per-side block for OPTION segments — lets an admin pause only BUY or only
    # SELL new entries (e.g. block option WRITING but allow buying). Resolved
    # per order: a BUY reads optionBuyTradingEnabled, a SELL optionSellTrading-
    # Enabled; when unset they fall back to the segment-wide tradingEnabled.
    optionBuyTradingEnabled: bool | None = None
    optionSellTradingEnabled: bool | None = None
    allowOvernight: bool | None = None
    # Expiry day
    expiryProfitHoldMinSeconds: int | None = None
    expiryLossHoldMinSeconds: int | None = None
    expiryDayIntradayMargin: float | None = None
    expiryDayOptionBuyMargin: float | None = None
    expiryDayOptionSellMargin: float | None = None
    # When ON the three expiry-day margin values above are interpreted as
    # % of notional (just like the regular `marginCalcMode = percent` path).
    # When OFF they're flat 🪙/lot — same shape as Fixed margin mode. Lets
    # admin pick the units for expiry day independently from the rest of
    # the segment (e.g. percent during normal trading but a punitive flat
    # 🪙 on expiry day to discourage last-minute carries).
    expiryDayMarginAsPercent: bool | None = None


class NettingFieldsRequired(BaseModel):
    """Defaults applied to every newly-seeded segment."""

    # Legacy-data tolerance (see NettingFieldsBase): normalise UPPERCASE enum
    # strings to lowercase before validation so old rows load cleanly.
    @field_validator(
        "commissionType", "chargeOn", "spreadType", "swapType", "premiumType", "premiumOn",
        "marginCalcMode", "optionBuyMarginCalcMode", "optionSellMarginCalcMode",
        mode="before", check_fields=False,
    )
    @classmethod
    def _normalise_enum_case(cls, v):
        return v.lower() if isinstance(v, str) else v

    # Lot
    minLots: float = 1.0
    orderLots: float = 1.0
    maxLots: float = 100.0
    maxExchangeLots: float = 1000.0
    # Per-side lot limits for INDEX OPTIONS (None = inherit the segment-wide lot).
    optionBuyMinLots: float | None = None
    optionBuyOrderLots: float | None = None
    optionBuyMaxLots: float | None = None
    optionBuyMaxExchangeLots: float | None = None
    optionSellMinLots: float | None = None
    optionSellOrderLots: float | None = None
    optionSellMaxLots: float | None = None
    optionSellMaxExchangeLots: float | None = None
    # Quantity
    minQty: float = 1.0
    perOrderQty: float = 1.0
    maxQtyPerScript: float = 100000.0
    # Value
    maxValue: float = 0.0  # 0 = no cap
    # Fixed Margin
    # Default = None so the resolver's defensive inference path kicks in
    # (sniffs intradayMargin > 100 → Times, else Fixed). Picking "percent"
    # here used to silently lock fresh seeds into legacy percent mode,
    # which then ignored Times intent from the admin matrix unless the
    # admin explicitly re-clicked the dropdown. None lets admin's typed
    # number drive the inference automatically.
    marginCalcMode: Literal["fixed", "times", "percent"] | None = None
    # Per-side margin mode for option Buy and Sell. NULL = inherit from
    # segment-level marginCalcMode above. See NettingFieldsBase docstring.
    optionBuyMarginCalcMode: Literal["fixed", "times", "percent"] | None = None
    optionSellMarginCalcMode: Literal["fixed", "times", "percent", "strike_pct"] | None = None
    intradayMargin: float = 100.0
    overnightMargin: float = 100.0
    # Option-specific columns default to None = inherit from segment-wide
    # intradayMargin / overnightMargin. Previously seeded to 100 / 15
    # which silently overrode the segment when admin set NSE_OPT
    # intradayMargin = 300 expecting all options to use 300. Now the
    # admin must explicitly type a number to override; blank/null means
    # "use whatever the segment says".
    optionBuyIntraday: float | None = None
    optionBuyOvernight: float | None = None
    optionSellIntraday: float | None = None
    optionSellOvernight: float | None = None
    # Options
    strikeFarPercent: float = 10.0
    # Brokerage
    commissionType: Literal["per_lot", "per_crore"] = "per_lot"
    commission: float = 20.0
    optionBuyCommission: float = 20.0
    optionSellCommission: float = 20.0
    chargeOn: Literal["open", "close", "both"] = "both"
    # Limit away — OFF by default; turning it on is an explicit admin decision.
    blockInsideDayRange: bool = False
    # Spread
    spreadType: Literal["fixed", "floating"] = "fixed"
    spreadPips: float = 0.0
    swapType: Literal["points", "percentage"] = "points"
    swapLong: float = 0.0
    swapShort: float = 0.0
    swapTime: str = "22:30"
    # % of notional charged when a position is carried overnight (0 = none).
    carryForwardChargePercent: float = 0.0
    # Overnight premium — see NettingFieldsBase. 0 = off.
    premiumType: Literal["percentage", "fixed"] = "percentage"
    premiumCharge: float = 0.0
    premiumOn: Literal["buy", "sell", "both"] = "both"
    premiumTime: str = "22:30"
    # Block
    isActive: bool = True
    tradingEnabled: bool = True
    # None → the side inherits the segment-wide tradingEnabled (default: both
    # allowed). Set to block only BUY or only SELL new option entries.
    optionBuyTradingEnabled: bool | None = None
    optionSellTradingEnabled: bool | None = None
    allowOvernight: bool = True
    # Expiry day
    expiryProfitHoldMinSeconds: int = 0
    expiryLossHoldMinSeconds: int = 0
    # Default = None so the resolver's "or effective_margin_pct" fallback
    # makes expiry-day margin inherit the regular intraday tier when admin
    # hasn't explicitly set a stricter value. Previously seeded to
    # 100 / 100 / 50 which silently dropped Times-mode leverage on every
    # contract's expiry day (e.g. MCX FUT 500× → 100× → 5× the margin).
    # `heal_legacy_percent_seeds()` resets existing rows that still hold
    # the legacy seed defaults to None on every boot. Admins who DO want
    # a stricter expiry tier type the value explicitly; that wins.
    expiryDayIntradayMargin: float | None = None
    expiryDayOptionBuyMargin: float | None = None
    expiryDayOptionSellMargin: float | None = None
    expiryDayMarginAsPercent: bool = True


class NettingSegment(TimestampMixin, NettingFieldsRequired):
    """One row per segment code."""

    name: Indexed(str, unique=True)  # type: ignore[valid-type]  # e.g. "NSE_EQ"
    displayName: str  # "NSE EQ"
    # UI cell-gating flags
    lotApplies: bool = True
    qtyApplies: bool = False
    optionApplies: bool = False
    expiryHoldApplies: bool = False
    futureApplies: bool = False

    class Settings:
        name = "netting_segments"
        indexes = [IndexModel([("name", ASCENDING)], unique=True)]


class NettingScriptOverride(TimestampMixin, NettingFieldsBase):
    """Per-symbol override within a segment — null fields inherit from segment.

    Tier scope (added 2026-05-20): a script override now optionally belongs
    to ONE tier. Both fields null → platform-wide (the historical default,
    set by super-admin and applies to everyone). `scope_admin_id` set →
    applies only to users whose `assigned_admin_id` matches that admin.
    `scope_broker_id` set → applies only to users whose `broker_ancestry`
    contains that broker. The unique index covers (segment, symbol, scope)
    so the same (segment, symbol) can have different overrides per tier
    without collision.

    Resolver picks the most-specific match (broker > admin > platform)
    when computing effective settings for a given user.
    """

    segment_id: PydanticObjectId
    segment_name: str  # denormalised for filter queries
    symbol: str
    tradingSymbol: str | None = None
    instrumentToken: int | None = None
    lotSize: float = 1.0
    # Tier scope — both null = platform-wide (super-admin authored).
    scope_admin_id: PydanticObjectId | None = None
    scope_broker_id: PydanticObjectId | None = None

    class Settings:
        name = "netting_script_overrides"
        indexes = [
            # Unique per (segment, symbol, scope) — null values are
            # treated as distinct keys by MongoDB, so platform +
            # per-admin + per-broker rows can coexist for the same
            # (segment, symbol).
            IndexModel(
                [
                    ("segment_name", ASCENDING),
                    ("symbol", ASCENDING),
                    ("scope_admin_id", ASCENDING),
                    ("scope_broker_id", ASCENDING),
                ],
                unique=True,
            ),
        ]


class UserSegmentOverride(TimestampMixin, NettingFieldsBase):
    """Per-user override on a segment (or specific symbol within segment)."""

    user_id: PydanticObjectId
    segment_name: str
    symbol: str | None = None  # None = applies to entire segment

    class Settings:
        name = "user_segment_overrides"
        indexes = [
            IndexModel(
                [("user_id", ASCENDING), ("segment_name", ASCENDING), ("symbol", ASCENDING)],
                unique=True,
            ),
        ]


class SubAdminSegmentOverride(TimestampMixin, NettingFieldsBase):
    """Per-sub-admin "global default" segment override.

    Layered between `NettingScriptOverride` (platform per-symbol) and
    `UserSegmentOverride` (per-user) in the resolver. Null fields inherit
    from the platform segment; populated fields apply to every user in
    this sub-admin's pool unless that user has their own override.

    Symbol-level scope is intentionally NOT supported here — that lives
    on the per-user override layer. Sub-admin defaults are segment-wide.
    """

    sub_admin_id: PydanticObjectId
    segment_name: str
    # False = this row just MIRRORS the super-admin's global (a snapshot); when
    # the SA changes the global it CASCADES into these rows so every admin stays
    # in sync automatically. True = the SA explicitly set THIS admin's segment
    # via the 3-dot editor, so the global cascade skips it (per-admin override).
    is_explicit: bool = False

    class Settings:
        name = "sub_admin_segment_overrides"
        indexes = [
            IndexModel(
                [("sub_admin_id", ASCENDING), ("segment_name", ASCENDING)],
                unique=True,
            ),
        ]


class SuperAdminSegmentOverride(TimestampMixin, NettingFieldsBase):
    """Super-admin's pool-default segment override.

    Symmetric to SubAdminSegmentOverride but for the super-admin's pool
    (users with `assigned_admin_id is None`). Decouples super-admin's
    "their pool" settings from the platform-wide `NettingSegment` seed
    defaults, so super-admin's edits no longer cascade into admin / broker
    pools as a shared fallback. Keyed by `super_admin_id` so the model
    supports multiple super-admin accounts in the future without a schema
    change. Null fields inherit from `NettingSegment` seeds.
    """

    super_admin_id: PydanticObjectId
    segment_name: str

    class Settings:
        name = "super_admin_segment_overrides"
        indexes = [
            IndexModel(
                [("super_admin_id", ASCENDING), ("segment_name", ASCENDING)],
                unique=True,
            ),
        ]


class BrokerSegmentOverride(TimestampMixin, NettingFieldsBase):
    """Per-broker "pool default" segment override.

    Layered above NettingScriptOverride and below UserSegmentOverride for
    users in a broker's pool (immediate broker = `broker_ancestry[-1]`).
    Sub-broker chains do NOT cascade — each broker's settings are
    independent of their parent broker. Null fields inherit from the
    NettingSegment seed (same as sub-admin override semantics).
    """

    broker_id: PydanticObjectId
    segment_name: str

    class Settings:
        name = "broker_segment_overrides"
        indexes = [
            IndexModel(
                [("broker_id", ASCENDING), ("segment_name", ASCENDING)],
                unique=True,
            ),
        ]


class ParentBrokerSegmentSetting(TimestampMixin, NettingFieldsBase):
    """What a broker's PARENT (super-admin, admin, or parent broker) set for
    that broker in the per-broker "Segment settings · <broker>" editor.

    Kept apart from `BrokerSegmentOverride`, which is the broker's OWN page
    (what its clients get). Both used to be one row, so a broker saving their
    own page overwrote what the parent had set for them. This row is the
    broker's bound: their own saves are checked against it, and it is never
    written by the broker themselves. It does not feed the client resolver.
    """

    broker_id: PydanticObjectId
    segment_name: str

    class Settings:
        name = "parent_broker_segment_settings"
        indexes = [
            IndexModel(
                [("broker_id", ASCENDING), ("segment_name", ASCENDING)],
                unique=True,
            ),
        ]
