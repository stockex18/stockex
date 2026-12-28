"""The user ledger splits into "Trading" and "Deposits & Withdrawals" tabs.

Client request (Dec 2026): deposits, withdrawals, wallet transfers and admin
adjustments should not sit among the trade entries. `GET /user/ledger` takes
`group=funds|trading|all`; the two groups never overlap and together hold
every entry, and each reports its own money in / out over the whole window.

The database is replaced with a fake; no Mongo / Redis.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Ns

import pytest

from app.api.v1.user import ledger as ledger_api
from app.models.transaction import TransactionType as T

START = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
USER = "u-funds"

# (type, amount) one a day; the screenshot's entries plus trade entries.
PLAN = [
    (T.ADJUSTMENT, 50_000.0),  # the admin's "M" +50,000
    (T.WALLET_TRANSFER, -50_000.0),  # to MCX wallet
    (T.WALLET_TRANSFER, 50_000.0),  # from Main wallet
    (T.PNL, -1_200.0),
    (T.CHARGES, -155.20),
    (T.DEPOSIT, 10_000.0),
    (T.SETTLEMENT_OUTSTANDING_BOOKED, -300.0),
    (T.WITHDRAWAL, -2_000.0),
    (T.REVERSAL, 40.0),
    (T.PNL, 900.0),
]


def _rows():
    out, bal = [], 0.0
    for i, (ttype, amt) in enumerate(PLAN):
        out.append(
            Ns(
                id=f"t{i:02d}",
                user_id=USER,
                created_at=START + timedelta(days=i),
                transaction_type=ttype,
                amount=str(amt),
                balance_before=str(bal),
                balance_after=str(bal + amt),
                description=ttype.value,
                reference_type=None,
                reference_id=None,
            )
        )
        bal += amt
    return out


ROWS = _rows()


def _match(t, q) -> bool:
    if t.user_id != q["user_id"]:
        return False
    rng = q.get("created_at", {})
    if "$gte" in rng and t.created_at < rng["$gte"]:
        return False
    if "$lte" in rng and t.created_at > rng["$lte"]:
        return False
    tt = q.get("transaction_type")
    v = t.transaction_type.value
    if isinstance(tt, dict):
        return v in tt["$in"] if "$in" in tt else v not in tt["$nin"]
    return tt is None or v == tt


class _Query:
    def __init__(self, rows):
        self._rows = rows

    def sort(self, key):
        return _Query(sorted(self._rows, key=lambda t: t.created_at, reverse=key.startswith("-")))

    def skip(self, n):
        return _Query(self._rows[n:])

    def limit(self, n):
        return _Query(self._rows[:n])

    async def to_list(self):
        return self._rows

    async def count(self):
        return len(self._rows)


class _FakeTxn:
    @staticmethod
    def find(q):
        return _Query([t for t in ROWS if _match(t, q)])


@pytest.fixture(autouse=True)
def fake_db(monkeypatch):
    monkeypatch.setattr(ledger_api, "WalletTransaction", _FakeTxn)
    monkeypatch.setattr(ledger_api, "_sanitize_narration", lambda t: t.description)


async def _get(**kw):
    args = {"from_date": None, "to_date": None, "limit": 200, "skip": 0, **kw}
    return (await ledger_api.ledger(Ns(id=USER), **args)).data


def _types(d):
    return [r["type"] for r in d["rows"]]


async def test_funds_tab_holds_money_movements_and_admin_adjustments():
    d = await _get(group="funds")
    assert sorted(_types(d)) == sorted(
        ["ADJUSTMENT", "WALLET_TRANSFER", "WALLET_TRANSFER", "DEPOSIT", "WITHDRAWAL"]
    )
    assert d["total"] == 5
    assert all(r["group"] == "funds" for r in d["rows"])


async def test_trading_tab_holds_only_trade_entries():
    d = await _get(group="trading")
    assert sorted(_types(d)) == sorted(["PNL", "PNL", "CHARGES", "SETTLEMENT_OUTSTANDING_BOOKED", "REVERSAL"])
    assert not {"DEPOSIT", "WITHDRAWAL", "WALLET_TRANSFER", "ADJUSTMENT"} & set(_types(d))
    assert all(r["group"] == "trading" for r in d["rows"])


async def test_the_two_tabs_split_everything_with_no_overlap():
    funds = {r["id"] for r in (await _get(group="funds"))["rows"]}
    trading = {r["id"] for r in (await _get(group="trading"))["rows"]}
    every = {r["id"] for r in (await _get())["rows"]}
    assert funds.isdisjoint(trading)
    assert funds | trading == every


async def test_every_transaction_type_lands_in_exactly_one_tab():
    # A type added later falls to Trading rather than vanishing from both.
    for ttype in T:
        assert ledger_api.group_of(ttype) in ("funds", "trading")
    assert ledger_api.group_of(T.ADJUSTMENT) == "funds"
    assert ledger_api.group_of(T.BROKER_CASCADE_BROKERAGE) == "trading"


async def test_all_is_unchanged_by_default():
    d = await _get()
    assert d["total"] == len(PLAN)
    assert d["group"] == "all"
    assert d["total_settlement_booked"] == 300


async def test_totals_cover_the_whole_window_not_just_the_page():
    d = await _get(group="funds", limit=2)
    assert len(d["rows"]) == 2
    assert d["total_credit"] == 50_000 + 50_000 + 10_000
    assert d["total_debit"] == 50_000 + 2_000
    t = await _get(group="trading", limit=1)
    assert t["total_credit"] == 940
    assert t["total_debit"] == pytest.approx(1_655.20)
    assert t["total_settlement_booked"] == 300


async def test_funds_tab_has_no_settlement_total():
    d = await _get(group="funds")
    assert d["total_settlement_booked"] == 0


async def test_paging_and_dates_work_inside_a_tab():
    d = await _get(group="funds", limit=2, skip=2)
    assert d["total"] == 5
    assert len(d["rows"]) == 2
    assert d["truncated"] is True
    w = await _get(group="funds", from_date=START + timedelta(days=4), to_date=START + timedelta(days=8))
    assert sorted(_types(w)) == ["DEPOSIT", "WITHDRAWAL"]


async def test_wallet_transfer_reads_as_words_not_a_code():
    d = await _get(group="funds")
    labels = {r["type"]: r["label"] for r in d["rows"]}
    assert labels["WALLET_TRANSFER"] == "Wallet transfer"
    assert labels["ADJUSTMENT"] == "Adjustment"
