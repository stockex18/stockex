"""A move between the user's own wallets shows as ONE ledger row.

Client request (Dec 2026): "Transfer to MCX wallet" (Main's row) and
"Transfer from Main wallet" (MCX's row) read as a double entry. The two rows
now share a transfer_id (leg "out" / "in"); the user ledger shows the pair as
one neutral row with both wallets' balance after it, and leaves transfers out
of money in / out. Older transfers get the same tags from
scripts/pair_wallet_transfers.py.

Runs against an in-memory Mongo (mongomock); no Redis.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Ns

import pytest
from beanie import PydanticObjectId, init_beanie
from bson import Decimal128, ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.api.v1.user import ledger as ledger_api
from app.models.transaction import TransactionType as T
from app.models.transaction import WalletTransaction
from app.services import segment_wallet_service as sws
from scripts.pair_wallet_transfers import pair_transfer_rows, transfer_id_for

USER = PydanticObjectId()
T0 = datetime(2026, 12, 14, 10, 30, tzinfo=UTC)


@pytest.fixture
async def db():
    await init_beanie(
        database=AsyncMongoMockClient()[f"ledger_xfer_{PydanticObjectId()}"],
        document_models=[WalletTransaction],
        skip_indexes=True,
    )


async def _row(sec, ttype, amount, after, narration, *, user=USER, ref_type=None, ref_id=None,
               tid=None, leg=None):
    t = WalletTransaction(
        user_id=user,
        transaction_type=ttype,
        amount=Decimal128(str(amount)),
        balance_before=Decimal128(str(after - amount)),
        balance_after=Decimal128(str(after)),
        reference_type=ref_type,
        reference_id=ref_id,
        narration=narration,
        transfer_id=tid,
        transfer_leg=leg,
    )
    t.created_at = T0 + timedelta(seconds=sec)
    await t.insert()
    return t


async def _ledger(**kw):
    args = {"from_date": None, "to_date": None, "limit": 200, "skip": 0, **kw}
    return (await ledger_api.ledger(Ns(id=USER), **args)).data


async def _screenshot_day():
    """The client's 14 Dec: admin adds 50,000, client moves it to MCX."""
    await _row(0, T.ADJUSTMENT, 50_000, 50_000, "t")
    tid = "MAIN->MCX:abc123"
    await _row(100, T.WALLET_TRANSFER, -50_000, 0, "Transfer to MCX wallet",
               ref_type="WALLET_TRANSFER", ref_id="MAIN->MCX", tid=tid, leg="out")
    await _row(100.4, T.WALLET_TRANSFER, 50_000, 114_149.11, "Transfer from Main wallet",
               ref_type="WALLET:MCX", ref_id="MAIN->MCX", tid=tid, leg="in")
    await _row(200, T.PNL, -1_000, 113_149.11, "Realized loss", ref_type="WALLET:MCX")


# ── The ledger ─────────────────────────────────────────────────────────


async def test_a_paired_transfer_is_one_row(db):
    await _screenshot_day()
    d = await _ledger(group="funds")
    assert d["total"] == 2  # the adjustment + ONE transfer row
    xfer = [r for r in d["rows"] if r["type"] == "WALLET_TRANSFER"]
    assert len(xfer) == 1
    r = xfer[0]
    assert r["particulars"] == "Main → MCX wallet"
    assert r["debit"] == 0 and r["credit"] == 0
    assert r["transfer"] == {
        "from": "Main", "to": "MCX", "amount": 50_000.0, "from_balance": 0.0, "to_balance": 114_149.11,
    }


async def test_transfers_are_not_money_in_or_out(db):
    await _screenshot_day()
    d = await _ledger(group="funds")
    assert d["total_credit"] == 50_000  # only the admin's adjustment
    assert d["total_debit"] == 0


async def test_all_view_also_shows_one_row(db):
    await _screenshot_day()
    d = await _ledger()
    assert d["total"] == 3
    assert [r["type"] for r in d["rows"]].count("WALLET_TRANSFER") == 1


async def test_untagged_older_pair_still_shows_both_rows(db):
    await _row(0, T.WALLET_TRANSFER, -5_000, 0, "Transfer to MCX wallet", ref_type="WALLET_TRANSFER")
    await _row(1, T.WALLET_TRANSFER, 5_000, 5_000, "Transfer from Main wallet", ref_type="WALLET:MCX")
    d = await _ledger(group="funds")
    assert d["total"] == 2
    assert all(r["transfer"] is None for r in d["rows"])
    assert d["total_credit"] == 5_000 and d["total_debit"] == 5_000  # as before


async def test_leaving_half_without_its_partner_shows_as_a_normal_row(db):
    await _row(0, T.WALLET_TRANSFER, -700, 300, "Transfer to MCX wallet",
               ref_type="WALLET_TRANSFER", tid="MAIN->MCX:lonely", leg="out")
    d = await _ledger(group="funds")
    assert d["rows"][0]["transfer"] is None
    assert d["rows"][0]["debit"] == 700


async def test_another_users_partner_is_never_used(db):
    other = PydanticObjectId()
    await _row(0, T.WALLET_TRANSFER, -900, 0, "Transfer to MCX wallet",
               ref_type="WALLET_TRANSFER", tid="MAIN->MCX:shared", leg="out")
    await _row(1, T.WALLET_TRANSFER, 900, 900, "Transfer from Main wallet",
               ref_type="WALLET:MCX", tid="MAIN->MCX:shared", leg="in", user=other)
    d = await _ledger(group="funds")
    assert d["rows"][0]["transfer"] is None


# ── New transfers are tagged when written ─────────────────────────────


async def test_transfer_tags_both_rows_with_one_id(db, monkeypatch):
    async def fake_main(user_id, amount, **kw):
        return await _row(0, kw["transaction_type"], float(amount), 1_000 + float(amount), kw["narration"],
                          ref_type=kw.get("reference_type"), ref_id=kw.get("reference_id"))

    async def fake_seg(user_id, kind, amount, **kw):
        return await _row(0.3, kw["transaction_type"], float(amount), 5_000 + float(amount), kw["narration"],
                          ref_type=f"WALLET:{kind}", ref_id=kw.get("reference_id"))

    async def plenty(user_id, kind):
        return 10**9

    monkeypatch.setattr(sws.wallet_service, "adjust", fake_main)
    monkeypatch.setattr(sws, "adjust", fake_seg)
    monkeypatch.setattr(sws, "_transferable", plenty)

    await sws.transfer(USER, "MAIN", "MCX", 250)
    rows = await WalletTransaction.find({"user_id": USER}).to_list()
    assert len(rows) == 2
    assert rows[0].transfer_id == rows[1].transfer_id
    assert rows[0].transfer_id.startswith("MAIN->MCX:")
    assert {r.transfer_leg for r in rows} == {"out", "in"}
    out = next(r for r in rows if r.transfer_leg == "out")
    assert float(str(out.amount)) == -250
    # The sweep still reads the old "<from>-><to>" reference.
    assert {r.reference_id for r in rows} == {"MAIN->MCX"}

    d = await _ledger(group="funds")
    assert d["total"] == 1 and d["rows"][0]["particulars"] == "Main → MCX wallet"


async def test_a_failed_transfer_is_not_tagged(db, monkeypatch):
    async def fake_main(user_id, amount, **kw):
        return await _row(0, kw["transaction_type"], float(amount), 1_000 + float(amount), kw["narration"],
                          ref_type=kw.get("reference_type"), ref_id=kw.get("reference_id"))

    async def broken_seg(user_id, kind, amount, **kw):
        raise RuntimeError("segment down")

    async def plenty(user_id, kind):
        return 10**9

    monkeypatch.setattr(sws.wallet_service, "adjust", fake_main)
    monkeypatch.setattr(sws, "adjust", broken_seg)
    monkeypatch.setattr(sws, "_transferable", plenty)
    with pytest.raises(RuntimeError):
        await sws.transfer(USER, "MAIN", "MCX", 250)
    rows = await WalletTransaction.find({"user_id": USER}).to_list()
    assert len(rows) == 2  # debit + "Reverted failed transfer"
    assert all(r.transfer_id is None for r in rows)


def test_transfer_id_round_trip():
    tid = sws.new_transfer_id("MCX", "MAIN")
    assert sws.transfer_kinds(tid) == ("MCX", "MAIN")
    assert sws.transfer_kinds("nonsense") is None
    assert sws.transfer_kinds(None) is None


# ── Pairing older transfers (scripts/pair_wallet_transfers.py) ─────────


def _doc(sec, amount, narration, ref_type, *, ref_id=None, user="u1", **extra):
    return {"_id": ObjectId(), "user_id": user, "amount": Decimal128(str(amount)),
            "created_at": T0 + timedelta(seconds=sec), "narration": narration,
            "reference_type": ref_type, "reference_id": ref_id, **extra}


def test_pairs_main_to_segment_and_back():
    rows = [
        _doc(0, -50_000, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX"),
        _doc(0.2, 50_000, "Transfer from Main wallet", "WALLET:MCX", ref_id="MAIN->MCX"),
        _doc(60, -5_000, "Transfer to Main wallet", "WALLET:MCX", ref_id="MCX->MAIN"),
        _doc(60.3, 5_000, "Transfer from MCX wallet", "WALLET_TRANSFER", ref_id="MCX->MAIN"),
    ]
    pairs = pair_transfer_rows(rows)
    assert [(p[2], p[3]) for p in pairs] == [("MAIN", "MCX"), ("MCX", "MAIN")]
    assert transfer_id_for(pairs[0][0], "MAIN", "MCX").startswith("MAIN->MCX:")


def test_pairs_auto_cover():
    rows = [
        _doc(0, -1_200, "Auto-cover MCX shortfall from main wallet", "WALLET:MCX"),
        _doc(0.1, 1_200, "Auto-cover from main wallet", "WALLET:MCX"),
    ]
    pairs = pair_transfer_rows(rows)
    assert [(p[2], p[3]) for p in pairs] == [("MAIN", "MCX")]


def test_never_pairs_a_revert_or_refund():
    rows = [
        _doc(0, -800, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX"),
        _doc(0.5, 800, "Reverted failed transfer", "WALLET_TRANSFER"),
        _doc(10, -300, "Auto-cover MCX shortfall from main wallet", "WALLET:MCX"),
        _doc(10.2, 300, "Auto-cover refund (MCX)", None),
    ]
    assert pair_transfer_rows(rows) == []


def test_does_not_pair_across_users_wide_gaps_or_different_amounts():
    rows = [
        _doc(0, -100, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX", user="u1"),
        _doc(0.1, 100, "Transfer from Main wallet", "WALLET:MCX", ref_id="MAIN->MCX", user="u2"),
        _doc(20, -200, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX"),
        _doc(45, 200, "Transfer from Main wallet", "WALLET:MCX", ref_id="MAIN->MCX"),  # 25 s later
        _doc(60, -300, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX"),
        _doc(60.1, 301, "Transfer from Main wallet", "WALLET:MCX", ref_id="MAIN->MCX"),
        _doc(80, -400, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX"),
        _doc(80.1, 400, "Transfer from Main wallet", "WALLET:NSE_BSE", ref_id="MAIN->NSE_BSE"),
    ]
    assert pair_transfer_rows(rows) == []


def test_two_quick_transfers_of_the_same_size_pair_in_order():
    rows = [
        _doc(0, -1_000, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX"),
        _doc(0.2, 1_000, "Transfer from Main wallet", "WALLET:MCX", ref_id="MAIN->MCX"),
        _doc(1, -1_000, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX"),
        _doc(1.2, 1_000, "Transfer from Main wallet", "WALLET:MCX", ref_id="MAIN->MCX"),
    ]
    pairs = pair_transfer_rows(rows)
    assert len(pairs) == 2
    assert [(p[0]["created_at"], p[1]["created_at"]) for p in pairs] == [
        (rows[0]["created_at"], rows[1]["created_at"]),
        (rows[2]["created_at"], rows[3]["created_at"]),
    ]


def test_skips_rows_already_tagged():
    rows = [
        _doc(0, -50, "Transfer to MCX wallet", "WALLET_TRANSFER", ref_id="MAIN->MCX", transfer_id="M->X:x"),
        _doc(0.1, 50, "Transfer from Main wallet", "WALLET:MCX", ref_id="MAIN->MCX", transfer_id="M->X:x"),
    ]
    assert pair_transfer_rows(rows) == []
