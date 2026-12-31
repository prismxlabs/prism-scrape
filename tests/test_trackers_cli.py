"""Offline tests for trackers_loader contract and trackers_cli fixture replay."""
import json
from pathlib import Path

import pytest

from prism_scrape import trackers_cli
from prism_scrape.trackers_loader import (
    LoaderSchema,
    TableBinding,
    build_upsert_sql,
    validate_output_dir,
    validate_record,
)

RELIANCE = "INE002A01018"
COFORGE = "INE591G01025"


def test_build_upsert_sql_requires_configured_schema_and_safe_idents():
    empty = LoaderSchema()
    assert not empty.is_configured()
    with pytest.raises(ValueError, match="not configured"):
        build_upsert_sql(empty, "announcements")

    schema = LoaderSchema(
        bindings={
            "announcements": TableBinding(
                table="public.tracker_event",
                dedup_column="dedup_key",
                column_map={"key": "dedup_key", "isin": "isin", "filed_at": "filed_at"},
            )
        }
    )
    sql, fields = build_upsert_sql(schema, "announcements")
    assert sql == (
        "INSERT INTO public.tracker_event (dedup_key, isin, filed_at) "
        "VALUES (%s, %s, %s) ON CONFLICT (dedup_key) DO NOTHING"
    )
    assert fields == ["key", "isin", "filed_at"]

    bad = LoaderSchema(
        bindings={
            "announcements": TableBinding(
                table="public.bad; DROP TABLE x",
                dedup_column="dedup_key",
                column_map={"key": "dedup_key"},
            )
        }
    )
    with pytest.raises(ValueError, match="Unsafe table"):
        build_upsert_sql(bad, "announcements")


def test_validate_record_and_cli_fixture_replay(tmp_path):
    assert validate_record({"key": "k1", "isin": RELIANCE, "filed_at": "2027-01-02", "source": "nse:x", "trackers": ["orders"]}) == []
    errs = validate_record({"key": "", "isin": "INE002A01081", "filed_at": "", "source": "nse:x", "trackers": ["bogus"]})
    assert "missing_or_blank:key" in errs
    assert "invalid_isin_check_digit:INE002A01081" in errs
    assert any(e.startswith("invalid_trackers:") for e in errs)

    # Full CLI offline replay across all feeds using synthetic valid-check-digit universe
    uni = tmp_path / "universe.csv"
    uni.write_text(
        "symbol,isin,current_isin,board\n"
        f"RELIANCE,{RELIANCE},{RELIANCE},main\n"
        f"COFORGE,{COFORGE},{COFORGE},main\n",
        encoding="utf-8",
    )
    fix = tmp_path / "fixtures"
    fix.mkdir()
    (fix / "announcements.json").write_text(json.dumps({"data": [
        {"symbol": "RELIANCE", "sm_name": "Reliance Industries", "sm_isin": RELIANCE, "seq_id": "1",
         "desc": "Credit Rating", "attchmntText": "CRISIL reaffirmed CRISIL AAA", "sort_date": "2027-01-02 10:00:00", "attchmntFile": ""},
    ]}))
    (fix / "integrated_results.json").write_text(json.dumps({"totalCount": 1, "data": [
        {"type": "Integrated Filing- Financials", "seq_Id": "11", "symbol": "COFORGE", "qe_Date": "31-DEC-2026",
         "consolidated": "Consolidated", "type_Sub": "Original", "broadcast_Date": "2027-01-03 18:00:00",
         "ixbrl": "https://nsearchives.nseindia.com/corporate/ixbrl/c.html", "pdf_attach": "null"},
    ]}))
    (fix / "shp.json").write_text(json.dumps({"by_symbol": {
        "RELIANCE": [{"symbol": "RELIANCE", "date": "31-Dec-2026", "pr_and_prgrp": "50.0", "public_val": "50.0", "employeeTrusts": "0", "revisedData": "N"}],
    }}))
    (fix / "itpit.json").write_text(json.dumps({"data": [
        {"symbol": "RELIANCE", "companyName": "Reliance Industries", "promoterName": "P1", "categoryPromoter": "Promoter",
         "type": "Equity Shares", "fromDtAllotment": "02-Jan-2027", "toDtAllotment": "02-Jan-2027",
         "buyNoOfShares": "100", "buyValueSecurities": "250000", "noSharesAcquisition": "5000", "brodcastDt": "04-Jan-2027 10:00:00"},
    ]}))
    (fix / "pitgg.json").write_text(json.dumps({"data": [
        {"appId": "77", "symbol": "COFORGE", "broadcastDateTime": "03-Jan-2027 12:00:00", "typeOfSubmission": "Original",
         "xmlFileName": "https://nsearchives.nseindia.com/corporate/pit.xml"},
    ]}))
    (fix / "sast.json").write_text(json.dumps({"data": [
        {"symbol": "RELIANCE", "company": "Reliance", "acquirerDate": "02-Jan-2027 to 02-Jan-2027",
         "timestamp": "03-Jan-2027 14:00:00", "acquirerName": "A1", "regType": "29(2)", "promoterType": "Y",
         "noOfShareAcq": "1000", "totAcqShare": "0.1", "attachement": "https://nsearchives.nseindia.com/corporate/s.pdf"},
    ]}))
    (fix / "pledge_events.json").write_text(json.dumps({"data": [
        {"symbol": "COFORGE", "companyName": "Coforge", "seqId": "55", "promoterName": "P1",
         "eventDetailsType": "Release", "eventDetailsFromDate": "02-Jan-2027", "eventDetailsToDate": "02-Jan-2027",
         "eventDetailsPerc": "0.5", "broadcastdate": "03-Jan-2027 15:00:00", "attachment": ""},
    ]}))
    (fix / "pledge_snapshots.json").write_text(json.dumps({"by_symbol": {
        "RELIANCE": [{"shp": "31-Dec-2026", "percPromoterShares": "0.00", "percSharesPledged": "1.20"}],
    }}))

    out = tmp_path / "out"
    rc = trackers_cli.main([
        "--universe", str(uni),
        "--fixture-dir", str(fix),
        "--out-dir", str(out),
        "--feed", "all",
        "--since", "2026-12-31",
        "--until", "2027-01-05",
    ])
    assert rc == 0
    report = validate_output_dir(out, write_report=False)
    assert report["ok"] is True
    assert report["total_records"] == 8
    assert report["cross_file_duplicates"] == 0
    assert report["by_feed"] == {
        "announcements": 1,
        "itpit": 1,
        "pitgg": 1,
        "pledge_events": 1,
        "pledge_snapshots": 1,
        "results": 1,
        "sast": 1,
        "shp": 1,
    }

    # Re-run: idempotent, 0 new rows written across all feeds!
    rc2 = trackers_cli.main([
        "--universe", str(uni),
        "--fixture-dir", str(fix),
        "--out-dir", str(out),
        "--feed", "all",
        "--since", "2026-12-31",
        "--until", "2027-01-05",
    ])
    assert rc2 == 0
    assert validate_output_dir(out, write_report=False)["total_records"] == 8

    # Validate-only mode
    rc3 = trackers_cli.main(["--out-dir", str(out), "--validate-only"])
    assert rc3 == 0
