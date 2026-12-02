"""Underlyings whose NAME has digits (SILVER100, NIFTYNXT50, SENSEX50, 3MINDIA).

BUG FIX (2 Dec 2026): the Scripts-tab typeahead cut every contract symbol at
its first digit, so SILVER10026DECFUT was listed as SILVER and "SILVER100"
was never offered; and a Scripts / per-user row containing a digit was read
as an exact contract, so a SILVER100FUT row applied to nothing.
"""

from __future__ import annotations

import pytest

from app.api.v1.admin.instruments import _extract_underlying
from app.services import netting_service as ns


@pytest.mark.parametrize(
    ("symbol", "name", "want"),
    [
        ("SILVER10026DECFUT", "SILVER100", "SILVER100"),
        ("SILVER10026DECFUT", None, "SILVER100"),
        ("SILVER26DECFUT", "SILVER", "SILVER"),
        ("SILVERM27FEBFUT", "SILVERM", "SILVERM"),
        ("NIFTYNXT5026DECFUT", "NIFTYNXT50", "NIFTYNXT50"),
        ("NIFTYNXT5026DECFUT", None, "NIFTYNXT50"),
        ("SENSEX5026DEC80000CE", "SENSEX50", "SENSEX50"),
        # weekly option: only the exchange name can tell SENSEX50 from SENSEX here
        ("SENSEX502612280000CE", "SENSEX50", "SENSEX50"),
        ("NIFTY2612225500PE", "NIFTY", "NIFTY"),
        ("NIFTY2612225500PE", None, "NIFTY"),
        ("BANKNIFTY26DEC52500CE", "BANKNIFTY", "BANKNIFTY"),
        ("M&M26DECFUT", "M&M", "M&M"),
        ("3MINDIA26DECFUT", "3MINDIA", "3MINDIA"),
        ("GOLD26DEC130000CE", "GOLD", "GOLD"),
        # a name that does not fit the symbol is ignored, the symbol decides
        ("GOLD26DECFUT", "SOMETHING", "GOLD"),
        ("RELIANCE", "RELIANCE", None),
        ("", None, None),
    ],
)
def test_typeahead_underlying(symbol, name, want):
    assert _extract_underlying(symbol, name) == want


@pytest.mark.parametrize(
    ("row", "want"),
    [
        ("SILVER100FUT", ("SILVER100", "FUT")),
        ("NIFTYNXT50FUT", ("NIFTYNXT50", "FUT")),
        ("SENSEX50CE", ("SENSEX50", "CE")),
        ("SILVERFUT", ("SILVER", "FUT")),
        ("NIFTYCE", ("NIFTY", "CE")),
        # real contracts stay exact-match rows
        ("SILVER10026DECFUT", None),
        ("NIFTY26DECFUT", None),
        ("NIFTY2612225500PE", None),
    ],
)
def test_scripts_row_with_digit_name_is_a_pattern(row, want):
    assert ns._split_pattern(row) == want


def test_silver100_pattern_covers_its_contracts_only():
    base, suf = ns._script_pattern("MCX_FUT", "SILVER100FUT")
    assert (base, suf) == ("SILVER100", "FUT")
    assert ns.is_contract_of_underlying("SILVER10026DECFUT", base, (suf,))
    assert not ns.is_contract_of_underlying("SILVER26DECFUT", base, (suf,))
    # and the plain SILVER pattern still does not reach SILVER100
    assert not ns.is_contract_of_underlying("SILVER10026DECFUT", "SILVER", ("FUT",))


@pytest.mark.parametrize(
    ("seg", "sym", "want"),
    [
        ("MCX_FUT", "SILVER100", "SILVER100"),
        ("NSE_IDX_FUT", "NIFTYNXT50", "NIFTYNXT50"),
        ("MCX_FUT", "SILVER", "SILVER"),
        ("MCX_FUT", "SILVER10026DECFUT", None),  # a contract → exact row
        ("NSE_EQ", "RELIANCE", None),            # not an F&O segment
    ],
)
def test_per_user_row_with_digit_name_is_an_underlying(seg, sym, want):
    assert ns._user_row_underlying(seg, sym) == want
