"""One-off (15 Dec 2026): the SA's brokerage share an admin paid out of their
SECURITY money is moved onto their WALLET, where it is taken from now on.

Why: drawn from the collateral, the wallet kept the super admin's share, so an
admin showed two numbers (JKM: wallet 2,10,948.03 vs his own 32,312.66).
Operator: "har jagah ek number".

Per admin (not Type 1 / pass-through), for the brokerage their security paid:
  1. security +X  (a BROKERAGE entry back; consumed returns to 0). Its ledger
     posting reverses the brokerage income once...
  2. ...and the income is posted again as the wallet charge, so the Brokerage
     Income ledger nets unchanged.
  3. wallet -X    (SA_BROKERAGE_SHARE). The super admin's wallet already got X
     when it was earned, so it does not move.

Dry run by default; --apply writes. Writes a JSON backup of each admin's
security row and wallet first. Safe to re-run: an admin already moved is
skipped.

    python -m scripts.move_sa_brokerage_to_wallet            # show
    python -m scripts.move_sa_brokerage_to_wallet --apply    # do it
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from bson import json_util

from app.core.database import init_database
from app.core.redis_client import init_redis
from app.models.admin_security import SecurityEntryType
from app.models.transaction import TransactionType
from app.models.user import User, UserRole
from app.services import admin_security_service, ledger_book_service, wallet_service
from app.services.admin_book_service import admin_type
from app.utils.decimal_utils import quantize_money

REF = "bkg-move-20261215"
NARR = "Correction 15 Dec: SA brokerage share moved from security to wallet"


async def main(apply: bool) -> None:
    await init_redis()
    await init_database()
    db = User.get_motor_collection().database
    backup_dir = Path.home() / "backups"
    backup_dir.mkdir(exist_ok=True)

    async for u in db["users"].find({"role": UserRole.ADMIN.value}):
        code = u.get("user_code")
        if admin_type(u)["n"] == 1:
            continue
        paid = Decimal(0)
        async for e in db["admin_security_entries"].find(
                {"admin_id": u["_id"], "entry_type": SecurityEntryType.BROKERAGE.value}):
            paid += e["amount"].to_decimal()
        x = quantize_money(-paid)  # brokerage the collateral paid, as a positive figure
        if x <= 0:
            print(f"{code}: nothing on security — skip")
            continue
        if await db["wallet_transactions"].find_one({"user_id": u["_id"], "reference_id": REF}):
            print(f"{code}: already moved — skip")
            continue
        w = await db["wallets"].find_one({"user_id": u["_id"]})
        bal = w["available_balance"].to_decimal() if w else Decimal(0)
        print(f"{code}: move {x:,.2f} — wallet {bal:,.2f} -> {bal - x:,.2f}, security consumed -> 0")
        if not apply:
            continue

        sec = await db["admin_security"].find_one({"admin_id": u["_id"]})
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        f = backup_dir / f"bkg-move-{code}-{stamp}.json"
        f.write_text(json_util.dumps({"security": sec, "wallet": w}, indent=2))
        print(f"  backup: {f}")

        await admin_security_service._apply(
            u["_id"], entry_type=SecurityEntryType.BROKERAGE, security_delta=x, narration=NARR)
        await ledger_book_service.post_earning(
            admin_id=u["_id"], kind="BROKERAGE", amount=x, narration=NARR, source_id=f"{REF}:{code}")
        await wallet_service.adjust(
            u["_id"], -x, transaction_type=TransactionType.SA_BROKERAGE_SHARE,
            narration=NARR, reference_type="CORRECTION", reference_id=REF)
        util = await admin_security_service.utilisation(u["_id"])
        w2 = await db["wallets"].find_one({"user_id": u["_id"]})
        print(f"  done: wallet {w2['available_balance'].to_decimal():,.2f}, "
              f"security consumed {util['consumed']}, lodged {util['lodged']}")
    print(json.dumps({"applied": apply}))


if __name__ == "__main__":
    asyncio.run(main("--apply" in sys.argv))
