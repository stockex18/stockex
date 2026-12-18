"""International commodities trade from the Forex wallet (client, 18 Dec 2026).

XAUUSD, XAGUSD, crude spot... (Infoway segment COMMODITIES) fell through the
resolver to the NSE wallet. They belong with forex. MCX commodities keep the
MCX wallet; US stocks / indices are unchanged.
"""

from __future__ import annotations

from pathlib import Path

from app.services.wallet_kinds import FOREX, MCX, NSE_BSE, wallet_kind_for_segment


def test_commodities_use_the_forex_wallet():
    assert wallet_kind_for_segment("COMMODITIES") == FOREX
    assert wallet_kind_for_segment("commodities") == FOREX


def test_everything_else_is_unchanged():
    assert wallet_kind_for_segment("MCX_FUTURE") == MCX
    assert wallet_kind_for_segment("FOREX") == FOREX
    assert wallet_kind_for_segment("CDS_FUTURE") == FOREX
    assert wallet_kind_for_segment("NSE_FUTURE") == NSE_BSE
    assert wallet_kind_for_segment("STOCKS") == NSE_BSE
    assert wallet_kind_for_segment("INDICES") == NSE_BSE


def test_the_user_app_mirror_agrees():
    src = (Path(__file__).resolve().parents[2] / "frontend-user" / "lib" / "wallets.ts").read_text(
        encoding="utf-8"
    )
    assert 'if (s.startsWith("COMMODIT")) return "FOREX";' in src
