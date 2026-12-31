"""Offline tests for NSE main-board universe, EQUITY_L parsing, and ISIN hygiene."""
import datetime as dt

import pytest

from prism_scrape.nse_universe import (
    MainBoardUniverse,
    check_master_completeness,
    isin_is_valid,
    norm_company_name,
    parse_equity_master,
    parse_listing_date,
)

# Real NSE ISINs with valid ISO 6166 check digits
RELIANCE = "INE002A01018"
COFORGE = "INE591G01025"
COFORGE_OLD = "INE591G01017"
HDFCBANK = "INE040A01034"
BAD_TRANSPOSED = "INE002A01081"


def test_isin_check_digit():
    assert isin_is_valid(RELIANCE)
    assert isin_is_valid(COFORGE)
    assert isin_is_valid(COFORGE_OLD)
    assert not isin_is_valid(BAD_TRANSPOSED)
    assert not isin_is_valid("INVALID")
    assert not isin_is_valid("")


def test_parse_listing_date_locale_independent():
    assert parse_listing_date("06-OCT-2008") == dt.date(2008, 10, 6)
    assert parse_listing_date("31-feb-2020") is None
    assert parse_listing_date("bad") is None


def test_parse_equity_master_leading_spaces_dedup_and_series_filter():
    csv_text = (
        "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
        f"RELIANCE,Reliance Industries Limited, EQ, 29-NOV-1995, 10, 1, {RELIANCE}, 10\n"
        f"COFORGE,Coforge Limited, BE, 30-AUG-2004, 10, 1, {COFORGE}, 10\n"
        f"COFORGE,Coforge Limited, EQ, 30-AUG-2004, 10, 1, {COFORGE}, 10\n"
        f"BADROW,Bad Checksum Ltd, EQ, 01-JAN-2020, 10, 1, {BAD_TRANSPOSED}, 10\n"
        f"SMETST,Some SME Ltd, SM, 01-JAN-2024, 10, 1000, {HDFCBANK}, 10\n"
    )
    parsed = parse_equity_master(csv_text, today=dt.date(2027, 1, 5))
    assert parsed.tail_complete is True
    assert parsed.stats["bad_isin"] == 1
    assert parsed.stats["series_out_of_scope"] == 1
    assert parsed.stats["duplicate_isin"] == 1
    assert [r["isin"] for r in parsed.rows] == sorted([RELIANCE, COFORGE])
    cof = next(r for r in parsed.rows if r["isin"] == COFORGE)
    assert cof["series"] == "EQ"  # EQ wins over BE regardless of file order
    assert len(cof["alternates"]) == 1
    assert parsed.present[HDFCBANK]["in_scope"] is False


def test_completeness_guards():
    assert check_master_completeness(n_accepted=100, n_bytes=5000, tail_complete=False)[0] == "REFUSED_INCOMPLETE"
    assert check_master_completeness(n_accepted=0, n_bytes=0, tail_complete=True)[0] == "REFUSED_INCOMPLETE"
    assert (
        check_master_completeness(
            n_accepted=2400, n_bytes=120000, tail_complete=True, prev_accepted=2600, prev_bytes=130000
        )[0]
        == "REFUSED_INCOMPLETE"
    )
    assert (
        check_master_completeness(
            n_accepted=2590, n_bytes=129500, tail_complete=True, prev_accepted=2600, prev_bytes=130000
        )[0]
        == "ACCEPTED"
    )
    assert (
        check_master_completeness(
            n_accepted=2590, n_bytes=110000, tail_complete=True, prev_accepted=2600, prev_bytes=130000
        )[0]
        == "REFUSED_INCOMPLETE"
    )


def test_universe_from_equity_master_plus_aliases_and_tri_state(tmp_path):
    master = tmp_path / "EQUITY_L.csv"
    master.write_text(
        "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
        f"COFORGE,Coforge Limited, EQ, 30-AUG-2004, 10, 1, {COFORGE}, 10\n"
        f"SMETST,Some SME Ltd, SM, 01-JAN-2024, 10, 1000, {HDFCBANK}, 10\n",
        encoding="utf-8",
    )
    aliases = tmp_path / "aliases.csv"
    aliases.write_text(
        f"isin,current_isin,symbol,board\n{COFORGE_OLD},{COFORGE},NIITTECH,main\n",
        encoding="utf-8",
    )
    u = MainBoardUniverse.from_csv(master, aliases_path=aliases)
    assert u.classify_isin(COFORGE) == ("main", COFORGE)
    assert u.classify_isin(COFORGE_OLD) == ("main", COFORGE)
    assert u.classify_isin(HDFCBANK) == ("not_main_board", None)
    assert u.classify_isin(RELIANCE) == ("unknown", None)
    assert u.classify_symbol_or_name(symbol="COFORGE") == ("main", COFORGE)
    assert u.classify_symbol_or_name(symbol="NIITTECH") == ("main", COFORGE)
    assert u.classify_symbol_or_name(company="Coforge Ltd.") == ("main", COFORGE)
    assert u.classify_symbol_or_name(symbol="NOPE") == ("unknown", None)
    assert norm_company_name("Reliance Industries Limited") == "reliance industries"


def test_universe_refuses_truncated_equity_master(tmp_path):
    master = tmp_path / "EQUITY_L.csv"
    # No trailing newline -> truncated
    master.write_text(
        "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
        f"RELIANCE,Reliance Industries Limited, EQ, 29-NOV-1995, 10, 1, {RELIANCE}, 10",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="REFUSED_INCOMPLETE"):
        MainBoardUniverse.from_csv(master)


def test_symbol_collision_does_not_resolve_last_wins():
    u = MainBoardUniverse(
        [
            {"symbol": "DUP", "isin": RELIANCE, "current_isin": RELIANCE, "board": "main"},
            {"symbol": "DUP", "isin": COFORGE, "current_isin": COFORGE, "board": "main"},
        ]
    )
    assert u.classify_symbol_or_name(symbol="DUP") == ("unknown", None)
