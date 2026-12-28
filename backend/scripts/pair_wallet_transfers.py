"""Pair the two rows of older wallet transfers so the user's ledger shows one.

A move between a user's own wallets (Main ↔ NSE / MCX / Crypto / Forex, and
the automatic "Auto-cover" top-up from Main) writes one WalletTransaction per
wallet. Since Dec 2026 new transfers are tagged as they happen (transfer_id +
transfer_leg "out" / "in", see segment_wallet_service.transfer); this script
tags the ones written before that, so the user's Ledger shows them as one row
too. It only sets those two fields: no amount or balance changes.

A pair is the same user, opposite amounts of the same size, the arriving row
written within 10 s after the leaving one, in a different wallet, and (when
both carry one) the same "<from>-><to>" reference. Revert / refund rows
("Reverted failed transfer", "Auto-cover refund") are never paired. Rows
already tagged are left alone, so it is safe to run again.

    python -m scripts.pair_wallet_transfers                  # dry run (default)
    python -m scripts.pair_wallet_transfers --user CL123     # dry run, one user
    python -m scripts.pair_wallet_transfers --apply          # write the tags
"""

from __future__ import annotations

import asyncio
import sys
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from typing import Any

from pymongo import UpdateOne

from app.core.database import init_database
from app.models.transaction import TransactionType, WalletTransaction
from app.models.user import User

MAX_GAP = timedelta(seconds=10)
_NEVER_PAIR = ("Reverted failed transfer", "Auto-cover refund")


def _amount(doc: dict[str, Any]) -> Decimal:
    return Decimal(str(doc.get("amount")))


def leg_kind(doc: dict[str, Any]) -> str | None:
    """The wallet a transfer row belongs to: "MAIN", a segment kind, or None."""
    narration = str(doc.get("narration") or "")
    ref_type = str(doc.get("reference_type") or "")
    if ref_type == "WALLET_TRANSFER":
        return "MAIN"  # transfer() writes Main's half with this reference_type
    if narration.startswith("Auto-cover") and "shortfall from main wallet" in narration:
        return "MAIN"  # cover_from_main's Main half carries the segment's ref type
    if ref_type.startswith("WALLET:"):
        return ref_type.split(":", 1)[1] or None
    return None


def _pairable(doc: dict[str, Any]) -> bool:
    narration = str(doc.get("narration") or "")
    return not narration.startswith(_NEVER_PAIR) and leg_kind(doc) is not None


def pair_transfer_rows(rows: list[dict[str, Any]]) -> list[tuple[dict, dict, str, str]]:
    """Pairs among untagged WALLET_TRANSFER rows: (out, in, from_kind, to_kind)."""
    by_user: dict[Any, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("transfer_id") or not _pairable(r):
            continue
        by_user[r["user_id"]].append(r)

    pairs: list[tuple[dict, dict, str, str]] = []
    for user_rows in by_user.values():
        user_rows.sort(key=lambda r: r["created_at"])
        ins = [r for r in user_rows if _amount(r) > 0]
        used: set[Any] = set()
        for out in (r for r in user_rows if _amount(r) < 0):
            src = leg_kind(out)
            best = None
            for cand in ins:
                if cand["_id"] in used:
                    continue
                gap = cand["created_at"] - out["created_at"]
                if gap < timedelta(seconds=-1):
                    continue
                if gap > MAX_GAP:
                    break  # ins are in time order; later ones are further away
                if _amount(cand) != -_amount(out) or leg_kind(cand) == src:
                    continue
                ref_out, ref_in = out.get("reference_id"), cand.get("reference_id")
                if ref_out and ref_in and ref_out != ref_in:
                    continue
                best = cand
                break
            if best is None:
                continue
            used.add(best["_id"])
            pairs.append((out, best, src, leg_kind(best)))
    return pairs


def transfer_id_for(out: dict[str, Any], src: str, dst: str) -> str:
    # Same shape as segment_wallet_service.new_transfer_id; derived from the
    # leaving row's id so a re-run would give the same value.
    return f"{src}->{dst}:{str(out['_id'])[-12:]}"


async def main(apply: bool, user_code: str | None) -> None:
    await init_database()
    coll = WalletTransaction.get_motor_collection()
    q: dict[str, Any] = {"transaction_type": TransactionType.WALLET_TRANSFER.value, "transfer_id": None}
    if user_code:
        u = await User.find_one({"user_code": user_code})
        if not u:
            print(f"user {user_code} not found")
            return
        q["user_id"] = u.id
    fields = {"user_id": 1, "amount": 1, "created_at": 1, "reference_type": 1, "reference_id": 1,
              "narration": 1, "transfer_id": 1}
    rows = await coll.find(q, fields).to_list(None)
    pairs = pair_transfer_rows(rows)

    paired_ids = {p[0]["_id"] for p in pairs} | {p[1]["_id"] for p in pairs}
    left = [r for r in rows if r["_id"] not in paired_ids]
    print(f"untagged WALLET_TRANSFER rows: {len(rows)}")
    print(f"pairs found: {len(pairs)}  (rows: {2 * len(pairs)})")
    print(f"left as single rows: {len(left)}")
    print("by direction:", dict(Counter(f"{p[2]}->{p[3]}" for p in pairs).most_common()))
    print("users:", len({p[0]['user_id'] for p in pairs}))
    for r in left[:10]:
        print("  single:", r["created_at"], r.get("narration"), str(r.get("amount")),
              r.get("reference_type"))
    for out, inn, src, dst in pairs[:5]:
        print(f"  pair: {out['created_at']} {src}->{dst} {abs(_amount(out))}"
              f"  ({out.get('narration')} / {inn.get('narration')})")

    if not apply:
        print("dry run - nothing written (add --apply to write the tags)")
        return
    ops = []
    for out, inn, src, dst in pairs:
        tid = transfer_id_for(out, src, dst)
        ops.append(UpdateOne({"_id": out["_id"], "transfer_id": None},
                             {"$set": {"transfer_id": tid, "transfer_leg": "out"}}))
        ops.append(UpdateOne({"_id": inn["_id"], "transfer_id": None},
                             {"$set": {"transfer_id": tid, "transfer_leg": "in"}}))
    if ops:
        res = await coll.bulk_write(ops, ordered=False)
        print(f"tagged {res.modified_count} rows ({len(pairs)} transfers)")


if __name__ == "__main__":
    args = sys.argv[1:]
    code = args[args.index("--user") + 1] if "--user" in args else None
    asyncio.run(main("--apply" in args, code))
