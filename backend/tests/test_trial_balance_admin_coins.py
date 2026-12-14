"""Trial Balance — Cash shows each admin's COINS on their party row (operator,
14 Dec: "admin ka coin hi dikha, same to same dono admin ka, fir match kara de").

The khaata balance it replaces counted different things from the wallet, so
Upendra read 12,33,911.31 there against 12,40,000 coins. The gap goes on one
line so the sheet still squares. Display only: no entry is written."""

import inspect
from decimal import Decimal as D

from app.services import ledger_book_service as svc

UP, JKM = "book-upendra", "book-jkm"
A_UP, A_JKM = "admin-upendra", "admin-jkm"


def _sheet():
    # The sheet as it read on 14 Dec (Debit > 0, Credit < 0). It squares.
    return {
        "admin_T1_leger": D("-1000000.00"), "Cash": D("-50000.00"), "Coins in hand": D("-273485.49"),
        JKM: D("-240814.07"), UP: D("1233911.31"),
        "Brokerage Income": D("218809.55"), "Games Income": D("-600.00"), "P&L Share Income": D("112178.70"),
    }


def test_the_sheet_squared_before():
    assert sum(_sheet().values()) == 0


def test_admin_rows_show_their_coins_and_the_sheet_still_squares():
    net = _sheet()
    gap = svc.swap_admin_party_for_coins(net, {UP: A_UP, JKM: A_JKM}, {A_UP: D("1240000.00"), A_JKM: D("210948.03")})
    assert net[UP] == D("1240000.00")  # same as his wallet
    assert net[JKM] == D("210948.03")
    assert gap == D("-457850.79")
    assert sum(net.values()) + gap == 0  # Balanced, with the gap line


def test_an_admin_with_no_wallet_shows_zero():
    net = {UP: D("5")}
    assert svc.swap_admin_party_for_coins(net, {UP: A_UP}, {}) == D("5")
    assert net[UP] == 0


def test_trial_balance_uses_it_and_adds_the_gap_line():
    src = inspect.getsource(svc.trial_balance)
    assert "swap_admin_party_for_coins(net, party_of, coins)" in src
    assert "ADMIN_COIN_GAP_NAME" in src
    assert '"role": UserRole.ADMIN.value' in inspect.getsource(svc._admin_coins_for)
