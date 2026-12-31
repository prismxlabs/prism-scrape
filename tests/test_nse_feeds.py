"""Offline tests for structured NSE feeds (results, SHP, IT-PIT, PIT-GG, SAST, pledges)."""
import datetime as dt
import json
from pathlib import Path

import pytest

from prism_scrape import nse_feeds, nse_forward
from prism_scrape.nse_universe import MainBoardUniverse

RELIANCE = "INE002A01018"
COFORGE = "INE591G01025"
COFORGE_OLD = "INE591G01017"
HDFCBANK = "INE040A01034"
UNKNOWN_ISIN = "INE999Z01019"  # absent from universe


@pytest.fixture
def universe():
    return MainBoardUniverse(
        [
            {"symbol": "RELIANCE", "isin": RELIANCE, "current_isin": RELIANCE, "board": "main", "company_name": "Reliance Industries Limited"},
            {"symbol": "COFORGE", "isin": COFORGE, "current_isin": COFORGE, "board": "main", "company_name": "Coforge Limited"},
            {"symbol": "COFORGE", "isin": COFORGE_OLD, "current_isin": COFORGE, "board": "main", "company_name": "NIIT Technologies Limited"},
            {"symbol": "SMEONE", "isin": HDFCBANK, "current_isin": HDFCBANK, "board": "sme", "company_name": "SME One Limited"},
        ]
    )


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_date_chunks_and_month_windows():
    assert nse_feeds.date_chunks(dt.date(2027, 1, 1), dt.date(2027, 1, 10), 4) == [
        (dt.date(2027, 1, 1), dt.date(2027, 1, 4)),
        (dt.date(2027, 1, 5), dt.date(2027, 1, 8)),
        (dt.date(2027, 1, 9), dt.date(2027, 1, 10)),
    ]
    assert nse_feeds.month_windows(dt.date(2026, 12, 20), dt.date(2027, 1, 5)) == [
        (dt.date(2026, 12, 20), dt.date(2026, 12, 31)),
        (dt.date(2027, 1, 1), dt.date(2027, 1, 5)),
    ]


def test_looks_like_result_rejects_akamai_html():
    assert nse_feeds.looks_like_result("pdf", b"%PDF-1.7 ...")
    assert not nse_feeds.looks_like_result("pdf", b"<html>Access Denied</html>")
    assert nse_feeds.looks_like_result("xml", b'<xbrli:xbrl xmlns:xbrli="x"></xbrli:xbrl>')
    assert not nse_feeds.looks_like_result("xml", b"<html>Access Denied</html>")
    assert nse_feeds.looks_like_result(
        "html", b"General Information About Company ... NSE Symbol ... ISIN"
    )
    assert not nse_feeds.looks_like_result("html", b"<html>Financial Results Access Denied</html>")


def test_results_capture_ranks_integrated_consolidated_and_ignores_stale_isin(universe, tmp_path):
    integrated = {
        "totalCount": 2,
        "data": [
            {
                "type": "Integrated Filing- Financials",
                "seq_Id": "10",
                "symbol": "COFORGE",
                "isin": COFORGE_OLD,  # feed prints pre-split ISIN; universe symbol wins
                "qe_Date": "31-DEC-2026",
                "consolidated": "Standalone",
                "type_Sub": "Original",
                "broadcast_Date": "03-Jan-2027 18:00:00",
                "ixbrl": "https://nsearchives.nseindia.com/corporate/ixbrl/cof_sa.html",
                "pdf_attach": "https://nsearchives.nseindia.com/corporate/null",
            },
            {
                "type": "Integrated Filing- Financials",
                "seq_Id": "11",
                "symbol": "COFORGE",
                "isin": COFORGE_OLD,
                "qe_Date": "31-DEC-2026",
                "consolidated": "Consolidated",
                "type_Sub": "Original",
                "broadcast_Date": "03-Jan-2027 18:05:00",
                "ixbrl": "https://nsearchives.nseindia.com/corporate/ixbrl/cof_con.html",
                "pdf_attach": "https://nsearchives.nseindia.com/corporate/cof_con.pdf",
            },
        ],
    }
    legacy = [
        {
            "period": "Quarterly",
            "seqNumber": "99",
            "symbol": "COFORGE",
            "toDate": "31-Dec-2026",
            "consolidated": "Consolidated",
            "broadCastDate": "03-Jan-2027 17:00:00",
            "xbrl": "https://nsearchives.nseindia.com/corporate/xbrl/cof.xml",
        },
        {
            "period": "Quarterly",
            "seqNumber": "100",
            "symbol": "NEWCO",
            "toDate": "31-Dec-2026",
            "consolidated": "Consolidated",
            "broadCastDate": "03-Jan-2027 17:30:00",
            "xbrl": "https://nsearchives.nseindia.com/corporate/xbrl/newco.xml",
        },
    ]

    def fetch(url, params):
        return integrated if url == nse_feeds.INTEGRATED_RESULTS_URL else legacy

    stats = nse_feeds.capture_results(
        universe, tmp_path, since=dt.date(2026, 12, 31), until=dt.date(2027, 1, 5), fetch_json=fetch
    )
    assert stats["written"] == 3 and stats["unknown_isin"] == 1
    recs = _read_jsonl(tmp_path / "nse_results.jsonl")
    best = next(r for r in recs if r["is_best_for_quarter"])
    assert best["seq_id"] == "11"
    assert best["isin"] == COFORGE
    assert best["fiscal_period"] == "Q3FY2027"
    assert best["pdf_url"].endswith("cof_con.pdf")
    q = _read_jsonl(tmp_path / "unknown_isins.jsonl")
    assert q[0]["symbol"] == "NEWCO"
    # Re-run writes zero new rows
    again = nse_feeds.capture_results(
        universe, tmp_path, since=dt.date(2026, 12, 31), until=dt.date(2027, 1, 5), fetch_json=fetch
    )
    assert again["written"] == 0 and again["duplicates"] == 3


def test_shp_validates_sum_to_100(universe, tmp_path):
    def fetch(url, params):
        if params["symbol"] == "RELIANCE":
            return [
                {"symbol": "RELIANCE", "date": "31-Dec-2026", "pr_and_prgrp": "50.30", "public_val": "49.70", "employeeTrusts": "0", "revisedData": "N"},
                {"symbol": "RELIANCE", "date": "30-Sep-2026", "pr_and_prgrp": "50.00", "public_val": "40.00", "employeeTrusts": "0", "revisedData": "N"},
            ]
        return []

    stats = nse_feeds.capture_shp(universe, tmp_path, fetch_json=fetch)
    assert stats["written"] == 1 and stats["rejected_validation"] == 1
    rec = _read_jsonl(tmp_path / "nse_shp.jsonl")[0]
    assert rec["isin"] == RELIANCE and rec["fiscal_period"] == "Q3FY2027"


def test_itpit_restamped_broadcast_deduped_and_holding_not_trade(universe, tmp_path):
    base_row = {
        "companyName": "Reliance Industries Limited",
        "promoterName": "Promoter Entity",
        "categoryPromoter": "Promoter Group",
        "type": "Equity Shares",
        "fromDtAllotment": "20-Dec-2026",
        "toDtAllotment": "20-Dec-2026",
        "buyNoOfShares": "1000",
        "buyValueSecurities": "1500000",
        "saleNoOfShares": "0",
        "saleValueSecurities": "0",
        "pledgeNoOfShares": "500",
        "pledgeValueSecurities": "750000",
        "noSharesAcquisition": "999999",  # settled holding balance, NOT a trade
        "brodcastDt": "22-Dec-2026 10:00:00",
    }
    restamped = dict(base_row, brodcastDt="02-Jan-2027 18:00:00")

    calls = {"n": 0}

    def fetch(url, params):
        calls["n"] += 1
        # Simulate first attempt paging glitch (repeat verbatim), second attempt clean.
        if calls["n"] == 1:
            return {"data": [base_row, base_row]}
        return {"data": [restamped]}

    s1 = nse_feeds.capture_itpit(
        universe,
        tmp_path,
        since=dt.date(2026, 12, 31),
        until=dt.date(2027, 1, 5),
        lookback_days=20,
        fetch_json=fetch,
        sleep_fn=lambda _s: None,
    )
    assert s1["glitch_repeats"] == 1
    assert s1["written"] == 2  # buy + pledge components (no fake 'allot' from holding!)
    assert s1["cursor_advanced"] is True
    recs = _read_jsonl(tmp_path / "nse_itpit.jsonl")
    assert {r["txn_type"] for r in recs} == {"buy", "pledge"}
    assert all(r["day_holding_shares"] == 999999.0 for r in recs)
    assert all(r["isin"] == RELIANCE for r in recs)


def test_pitgg_sast_pledge_events_and_snapshot(universe, tmp_path):
    def fetch(url, params):
        if url == nse_feeds.PITGG_URL:
            return {"data": [{"appId": "9001", "symbol": "COFORGE", "broadcastDateTime": "03-Jan-2027 12:00:00", "typeOfSubmission": "Original", "xmlFileName": "https://nsearchives.nseindia.com/corporate/pit.xml"}]}
        if url == nse_feeds.SAST_URL:
            return {"data": [{"symbol": "RELIANCE", "company": "Reliance Industries Limited", "acquirerDate": "02-Jan-2027 to 02-Jan-2027", "timestamp": "03-Jan-2027 13:00:00", "acquirerName": "Acquirer Ltd", "regType": "29(2)", "promoterType": "Y", "noOfShareAcq": "10000", "totAcqShare": "0.5", "attachement": "https://nsearchives.nseindia.com/corporate/sast.pdf"}]}
        if url == nse_feeds.PLEDGE_EVENTS_URL:
            return {"data": [{"symbol": "COFORGE", "companyName": "Coforge Limited", "seqId": "55", "promoterName": "Promoter A", "eventDetailsType": "Creation", "eventDetailsTypeEncumb": "Pledge", "eventDetailsFromDate": "02-Jan-2027", "eventDetailsToDate": "02-Jan-2027", "eventDetailsPerc": "1.5", "encumbPerc": "2.0", "postEventHoldingPerc": "3.5", "preeventHoldingPerc": "30.0", "broadcastdate": "03-Jan-2027 15:00:00", "attachment": "https://nsearchives.nseindia.com/corporate/pledge.pdf"}]}
        if url == nse_feeds.PLEDGE_SNAPSHOT_URL:
            return {"data": [{"shp": "31-Dec-2026", "percPromoterShares": "0.00", "percSharesPledged": "1.23"}]} if params["symbol"] == "RELIANCE" else {"data": []}
        return {"data": []}

    s_gg = nse_feeds.capture_pitgg(universe, tmp_path, since=dt.date(2026, 12, 31), until=dt.date(2027, 1, 5), fetch_json=fetch)
    s_sast = nse_feeds.capture_sast(universe, tmp_path, since=dt.date(2026, 12, 31), until=dt.date(2027, 1, 5), fetch_json=fetch)
    s_pe = nse_feeds.capture_pledge_events(universe, tmp_path, since=dt.date(2026, 12, 31), until=dt.date(2027, 1, 5), fetch_json=fetch)
    s_ps = nse_feeds.capture_pledge_snapshots(universe, tmp_path, fetch_json=fetch, captured_on=dt.date(2027, 1, 5))
    assert s_gg["written"] == 1
    assert s_sast["written"] == 1
    assert s_pe["written"] == 1
    assert s_ps["written"] == 1 and s_ps["empty"] == 1
    snap = _read_jsonl(tmp_path / "nse_pledge_snapshots.jsonl")[0]
    assert snap["promoter_pledge_pct"] == 0.0 and snap["total_pledged_pct"] == 1.23


def test_announcements_chunking_inclusive_cursor_and_unknown_quarantine(universe, tmp_path):
    calls = []

    def fetch(url, params):
        calls.append(params)
        return {
            "data": [
                {"symbol": "COFORGE", "sm_name": "Coforge", "sm_isin": COFORGE_OLD, "seq_id": "1", "desc": "Bagging/Receiving of orders/contracts", "attchmntText": "Won order from NHAI worth Rs 100 crore", "sort_date": "2026-12-31 23:45:00", "attchmntFile": "COF_31122026.pdf"},
                {"symbol": "NEWIPO", "sm_name": "New IPO Ltd", "sm_isin": UNKNOWN_ISIN, "seq_id": "2", "desc": "Updates", "attchmntText": "Hello", "sort_date": "2027-01-02 10:00:00", "attchmntFile": "-"},
                {"symbol": "SMEONE", "sm_name": "SME One", "sm_isin": HDFCBANK, "seq_id": "3", "desc": "Updates", "attchmntText": "SME filing", "sort_date": "2027-01-02 11:00:00", "attchmntFile": ""},
            ]
        }

    stats = nse_forward.capture(
        universe,
        tmp_path,
        since=dt.date(2026, 12, 31),
        until=dt.date(2027, 1, 10),
        chunk_days=5,
        cursor_inclusive=True,
        fetch_json=fetch,
    )
    assert stats["chunks"] == 3  # 31-Dec..04-Jan, 05-Jan..09-Jan, 10-Jan..10-Jan
    assert stats["written"] == 1 and stats["not_main_board"] == 3 and stats["unknown_isin"] == 3
    rec = _read_jsonl(tmp_path / nse_forward.OUTPUT_FILE)[0]
    assert rec["isin"] == COFORGE
    assert rec["attachment_url"] == "https://nsearchives.nseindia.com/corporate/COF_31122026.pdf"
    assert set(rec["trackers"]) == {"orders", "government_contracts"}
    assert _read_jsonl(tmp_path / "unknown_isins.jsonl")[0]["filed_isin"] == UNKNOWN_ISIN
