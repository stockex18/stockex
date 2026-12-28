"""User ledger — wallet transactions formatted as a running ledger.

Each row carries:
  • `type` — machine-readable transaction_type (DEPOSIT, CHARGES,
    PNL, SETTLEMENT_OUTSTANDING_BOOKED, …) for the UI to colour-code
  • `is_settlement` — fast flag so the row stands out in the table
  • `label` — human-readable category (e.g. "Brokerage", "Trade loss",
    "Settlement booked") that the user reads at a glance
  • `particulars` — long-form description with the underlying narration
  • `debit` / `credit` — split signed amount into the two columns
  • `balance` — available_balance after this txn (continuous across rows)

The aggregate fields the dashboard cards lean on:
  • `opening_balance` — first row's balance_before
  • `closing_balance` — last row's balance_after
  • `total_settlement_booked` — sum of magnitudes of every
    SETTLEMENT_OUTSTANDING_BOOKED row in this window, so the user
    sees the SETTLEMENT total prominently even if the ledger spans
    multiple trades.

Sanitisation: admin-internal transactions (REVERSAL of reopens,
SETTLEMENT_OUTSTANDING_RECOVERY from reopen unwinds, manual ADJUSTMENT
corrections) get their narrations stripped of internal terminology
("Reopen", "admin user code", "STOP_OUT", etc.) and shown to the user
as generic "Trade adjustment" rows so the user doesn't see when an
admin has corrected a position. Symbol is preserved so the user can
identify which instrument the row relates to.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query

from app.core.dependencies import CurrentUser
from app.models.transaction import TransactionType, WalletTransaction
from app.schemas.common import APIResponse
from app.services import segment_wallet_service, wallet_kinds

router = APIRouter(prefix="/ledger", tags=["user-ledger"])


# Human-readable label for each transaction type. Kept locally so the
# wording can iterate without a frontend deploy.
_LABELS: dict[TransactionType, str] = {
    TransactionType.DEPOSIT: "Deposit",
    TransactionType.WITHDRAWAL: "Withdrawal",
    TransactionType.TRADE: "Trade",
    TransactionType.BROKERAGE: "Brokerage",
    TransactionType.CHARGES: "Brokerage / charges",
    TransactionType.PNL: "Realised P&L",
    TransactionType.ADJUSTMENT: "Adjustment",
    TransactionType.BONUS: "Bonus credit",
    TransactionType.PENALTY: "Penalty debit",
    TransactionType.PROMO: "Promo credit",
    TransactionType.INTER_USER: "Inter-user transfer",
    # REVERSAL gets a neutral label on the user side. Internally a
    # REVERSAL row is written when an admin reopens a closed position,
    # but the user doesn't need to know that — to them it's just a
    # trade-side adjustment that brings the ledger back in line.
    TransactionType.REVERSAL: "Trade adjustment",
    TransactionType.PNL_SHARING_PAYOUT: "P&L sharing payout",
    TransactionType.PNL_SHARING_RECEIPT: "P&L sharing receipt",
    TransactionType.SETTLEMENT_OUTSTANDING_BOOKED: "Settlement booked",
    TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY: "Settlement recovered",
    TransactionType.PREMIUM_CHARGE: "Overnight premium",
    TransactionType.WALLET_TRANSFER: "Wallet transfer",
    TransactionType.GAMES_TRANSFER_IN: "Transfer to Games",
    TransactionType.GAMES_TRANSFER_OUT: "Transfer from Games",
    TransactionType.REFERRAL_COMMISSION: "Referral credit",
    TransactionType.PLATFORM_CHARGE: "Platform charge",
}


# The ledger's two groups (client request, Dec 2026): money moving in and out
# of the account goes to the "Deposits & Withdrawals" tab, everything a trade
# causes stays under "Trading". Admin adjustments count as funds: they are
# almost always money an admin added or took off by hand (the client chose
# this, knowing a trade corrected by an adjustment shows there too). Any type
# not listed here is a trading entry, so a new type never vanishes from both.
FUNDS_TYPES: frozenset[TransactionType] = frozenset(
    {
        TransactionType.DEPOSIT,
        TransactionType.WITHDRAWAL,
        TransactionType.WALLET_TRANSFER,
        TransactionType.ADJUSTMENT,
        TransactionType.BONUS,
        TransactionType.PROMO,
        TransactionType.PENALTY,
        TransactionType.REFERRAL_COMMISSION,
        TransactionType.INTER_USER,
        TransactionType.GAMES_TRANSFER_IN,
        TransactionType.GAMES_TRANSFER_OUT,
        TransactionType.PLATFORM_CHARGE,
    }
)
_FUNDS_VALUES = sorted(t.value for t in FUNDS_TYPES)

LedgerGroup = Literal["all", "trading", "funds"]


def group_of(ttype: TransactionType) -> str:
    """'funds' or 'trading' — the tab an entry belongs to."""
    return "funds" if ttype in FUNDS_TYPES else "trading"


def _money_in_out(rows: list[Any]) -> tuple[float, float]:
    """(credits, debits) of these rows. A move between the user's own wallets
    is neither money in nor out, so a paired transfer is left out."""
    credit = debit = 0.0
    for t in rows:
        if getattr(t, "transfer_leg", None):
            continue
        amt = float(str(t.amount))
        if amt > 0:
            credit += amt
        else:
            debit -= amt
    return credit, debit


async def _arrived_halves(user_id: Any, rows: list[Any]) -> dict[str, Any]:
    """The arriving half of each paired transfer on this page, by transfer_id."""
    out_ids = [t.transfer_id for t in rows if getattr(t, "transfer_leg", None) == "out" and t.transfer_id]
    if not out_ids:
        return {}
    found = await WalletTransaction.find(
        {"user_id": user_id, "transfer_id": {"$in": out_ids}, "transfer_leg": "in"}
    ).to_list()
    return {p.transfer_id: p for p in found}


def _merged_transfer(out_row: Any, in_row: Any) -> dict[str, Any] | None:
    """The one-row view of a move between the user's own wallets.

    `out_row` is the wallet the money left, `in_row` the one it reached (same
    transfer_id). None when the row isn't the leaving half of a complete pair,
    so it shows as an ordinary row."""
    if in_row is None or getattr(out_row, "transfer_leg", None) != "out":
        return None
    kinds = segment_wallet_service.transfer_kinds(getattr(out_row, "transfer_id", None))
    if kinds is None:
        return None
    src, dst = kinds
    return {
        "from": wallet_kinds.LABELS.get(src, src),
        "to": wallet_kinds.LABELS.get(dst, dst),
        "amount": abs(float(str(out_row.amount))),
        "from_balance": float(str(out_row.balance_after)),
        "to_balance": float(str(in_row.balance_after)),
    }


# Words / patterns that leak internal admin actions into the user's
# ledger. When any of these appears in a row's narration on a sensitive
# transaction type (REVERSAL / ADJUSTMENT / SETTLEMENT_OUTSTANDING_*),
# we strip the original narration and emit a generic replacement.
_LEAK_PATTERNS = re.compile(
    r"(reopen|stop[\s_-]?out|reopened by|admin |unwind|over-credit|"
    r"double-count|counter-reversal|by ADM\d+|by SUP\d+|by BRK\d+|"
    r"ADM\d+|SUP\d+|BRK\d+|closed by [A-Z_]+)",
    re.IGNORECASE,
)

# Extracts an instrument symbol from a narration like
# "Reopen DIVISLAB26MAYFUT — reverse cash portion only ..." or
# "Realized loss on NIFTY26MAY23950CE close" — anything in CAPS with
# digits, optionally ending in CE/PE/FUT. Used to preserve the
# user-visible identifier when we strip the rest of the line.
_SYMBOL_RE = re.compile(r"\b([A-Z]+\d[A-Z0-9]*(?:CE|PE|FUT)?)\b")


def _sanitize_narration(t: WalletTransaction) -> str:
    """Return a user-safe narration for the ledger row.

    Most transaction types pass through unchanged — DEPOSIT, CHARGES,
    PNL, SETTLEMENT_OUTSTANDING_BOOKED all carry information the user
    legitimately needs. Only the admin-internal types get rewritten:

      • REVERSAL — used both for SL/TP-bracket close reversals AND for
        admin reopens. We can't distinguish them from the row alone,
        so both get the generic "Trade adjustment" line.
      • ADJUSTMENT — used for manual admin corrections (wallet credits,
        bug fixes). Show as generic "Adjustment" unless it's a
        user-facing deposit narration (which keeps DEPOSIT type).
      • SETTLEMENT_OUTSTANDING_RECOVERY — written when settlement debt
        clears either against a deposit OR via a reopen unwind. The
        deposit-driven recovery is fine to surface; the reopen-driven
        one leaks the admin action and gets scrubbed.
    """
    raw = t.narration or ""
    ttype = t.transaction_type

    if ttype not in (
        TransactionType.REVERSAL,
        TransactionType.ADJUSTMENT,
        TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY,
    ):
        return raw

    if not _LEAK_PATTERNS.search(raw):
        # No admin-action terminology in the narration; safe to keep.
        return raw

    # Pull the symbol so the user can still identify which instrument
    # the adjustment relates to (otherwise the row looks orphan).
    sym_match = _SYMBOL_RE.search(raw)
    sym = sym_match.group(1) if sym_match else None

    if ttype == TransactionType.REVERSAL:
        return f"Trade adjustment — {sym}" if sym else "Trade adjustment"
    if ttype == TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY:
        return "Settlement adjustment"
    # ADJUSTMENT
    return "Adjustment"


@router.get("", response_model=APIResponse[dict])
async def ledger(
    user: CurrentUser,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    skip: int = Query(default=0, ge=0),
    *,
    group: LedgerGroup = "all",
):
    """One page of the ledger for a date window (no window = all time).

    `skip` + `limit` page through the window newest-first, and `total` is the
    window's full entry count, so the user can browse their whole history —
    the page used to load only the last month, capped at 1,000 entries, while
    Reports could go back to "All time". Opening / closing balance and the
    settlement total cover the whole window, not just the page shown.

    `group` picks a tab: "funds" (deposits, withdrawals, wallet transfers,
    admin adjustments … see FUNDS_TYPES), "trading" (everything else) or
    "all". For a group, `total_credit` / `total_debit` sum that group over the
    whole window; the balances stay the real wallet balance at either end.
    """
    q: dict[str, Any] = {"user_id": user.id}
    if from_date or to_date:
        q["created_at"] = {}
        if from_date:
            q["created_at"]["$gte"] = from_date
        if to_date:
            q["created_at"]["$lte"] = to_date
    window_q = dict(q)
    if group == "funds":
        q["transaction_type"] = {"$in": _FUNDS_VALUES}
    elif group == "trading":
        q["transaction_type"] = {"$nin": _FUNDS_VALUES}
    # One row per move between the user's own wallets: the arriving half of a
    # paired transfer is folded into the leaving half below (client request,
    # Dec 2026: "Transfer to MCX" + "Transfer from Main" read as a double entry).
    q["transfer_leg"] = {"$ne": "in"}
    # Newest first, THEN cut. Sorting ascending and cutting kept the oldest
    # `limit` rows of the window, so a busy account's ledger stopped days before
    # today and the page looked empty of anything recent.
    rows = await WalletTransaction.find(q).sort("-created_at").skip(skip).limit(limit).to_list()
    total = await WalletTransaction.find(q).count()

    # Window-wide figures: the newest entry closes the window, the oldest opens it.
    newest = await WalletTransaction.find(q).sort("-created_at").limit(1).to_list()
    oldest = await WalletTransaction.find(q).sort("+created_at").limit(1).to_list()
    closing = float(str(newest[0].balance_after)) if newest else None
    opening = float(str(oldest[0].balance_before)) if oldest else None
    # Settlement bookings are trading entries, so the funds tab has none.
    settlements = (
        []
        if group == "funds"
        else await WalletTransaction.find(
            {**window_q, "transaction_type": TransactionType.SETTLEMENT_OUTSTANDING_BOOKED.value}
        ).to_list()
    )
    # Magnitude of each booking — the amount is always negative on
    # SETTLEMENT_OUTSTANDING_BOOKED rows, so abs() gives the summary figure.
    total_settlement_booked = sum(abs(float(str(t.amount))) for t in settlements)

    # Money in / out of this tab over the whole window (not just this page).
    # Only for a group: "All" mixes both, and a big all-time window would load
    # every entry just to add it up.
    total_credit = total_debit = 0.0
    if group != "all":
        total_credit, total_debit = _money_in_out(await WalletTransaction.find(q).to_list())
    arrived = await _arrived_halves(user.id, rows)

    out = []
    for t in rows:
        d = float(str(t.amount))
        is_settlement = (
            t.transaction_type == TransactionType.SETTLEMENT_OUTSTANDING_BOOKED
        )

        label = _LABELS.get(t.transaction_type, t.transaction_type.value)
        particulars = _sanitize_narration(t)
        row: dict[str, Any] = {
            "id": str(t.id),
            "date": t.created_at,
            "type": t.transaction_type.value,
            "group": group_of(t.transaction_type),
            "label": label,
            "is_settlement": is_settlement,
            "particulars": particulars,
            "debit": -d if d < 0 else 0.0,
            "credit": d if d > 0 else 0.0,
            "balance": float(str(t.balance_after)),
            "reference_type": t.reference_type,
            "reference_id": t.reference_id,
            "transfer": None,
        }
        merged = _merged_transfer(t, arrived.get(getattr(t, "transfer_id", None) or ""))
        if merged:
            # One neutral row: no debit / credit, both wallets' balances after.
            row.update(
                particulars=f"{merged['from']} → {merged['to']} wallet",
                debit=0.0,
                credit=0.0,
                transfer=merged,
            )
        out.append(row)
    return APIResponse(
        data={
            "rows": out,
            "opening_balance": opening or 0.0,
            "closing_balance": closing or 0.0,
            "total_settlement_booked": total_settlement_booked,
            "group": group,
            "total_credit": round(total_credit, 2),
            "total_debit": round(total_debit, 2),
            "count": len(out),
            # Every entry in the window, for paging (`skip` / `limit`).
            "total": total,
            "skip": skip,
            # True when the window holds more entries than this page — kept
            # for older app builds that load one batch and say "partial".
            "truncated": skip + len(out) < total,
        }
    )
