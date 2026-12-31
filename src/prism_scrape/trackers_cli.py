"""CLI entrypoint for NSE main-board tracker forward capture (local JSONL only).

Examples:
    # Offline fixture replay + contract validation (zero network, zero DB)
    python3 -m prism_scrape.trackers_cli \\
        --universe tests/fixtures/nse/universe.csv \\
        --fixture-dir tests/fixtures/nse \\
        --out-dir /tmp/trackers_smoke \\
        --since 2026-12-31 --until 2027-01-05 \\
        --skip-isin-checksum

    # Live read-only capture to local JSONL (no DB writes)
    python3 -m prism_scrape.trackers_cli \\
        --universe /path/to/main_board_universe.csv \\
        --aliases /path/to/isin_aliases.csv \\
        --out-dir /path/to/state \\
        --feed all --chunk-days 7
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from prism_scrape import nse_attachments, nse_feeds, nse_forward, prism_trackers_schema
from prism_scrape.nse_universe import MainBoardUniverse
from prism_scrape.trackers_loader import validate_output_dir

ALL_FEEDS = (
    "announcements",
    "results",
    "shp",
    "itpit",
    "pitgg",
    "sast",
    "pledge_events",
    "pledge_snapshots",
)

_FIXTURE_FILES = {
    nse_forward.ANNOUNCEMENTS_URL: "announcements.json",
    nse_feeds.INTEGRATED_RESULTS_URL: "integrated_results.json",
    nse_feeds.LEGACY_RESULTS_URL: "legacy_results.json",
    nse_feeds.SHP_URL: "shp.json",
    nse_feeds.ITPIT_URL: "itpit.json",
    nse_feeds.PITGG_URL: "pitgg.json",
    nse_feeds.SAST_URL: "sast.json",
    nse_feeds.PLEDGE_EVENTS_URL: "pledge_events.json",
    nse_feeds.PLEDGE_SNAPSHOT_URL: "pledge_snapshots.json",
}


def _make_fixture_fetcher(fixture_dir: Path):
    def _fetch(url: str, params: dict) -> object:
        fname = _FIXTURE_FILES.get(url)
        if not fname:
            return {"data": []}
        path = fixture_dir / fname
        if not path.exists():
            return {"data": []}
        data = json.loads(path.read_text(encoding="utf-8"))
        # Support symbol-keyed dict fixtures for SHP / pledge snapshots.
        if isinstance(data, dict) and "by_symbol" in data:
            sym = str(params.get("symbol") or "").upper()
            return data["by_symbol"].get(sym, [])
        return data

    return _fetch


def _parse_date(raw: str) -> dt.date:
    return dt.date.fromisoformat(raw)


def _selected_feeds(requested: list[str] | None) -> list[str]:
    if not requested or "all" in requested:
        return list(ALL_FEEDS)
    seen: list[str] = []
    for name in requested:
        norm = name.replace("-", "_")
        if norm not in ALL_FEEDS:
            raise ValueError(f"Unknown feed: {name!r}")
        if norm not in seen:
            seen.append(norm)
    return seen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="NSE main-board tracker forward capture (local JSONL only; no DB writes)."
    )
    parser.add_argument("--universe", required=False, help="Main-board CSV or EQUITY_L.csv")
    parser.add_argument("--aliases", required=False, help="Optional old-ISIN alias CSV")
    parser.add_argument("--out-dir", required=True, help="Local output folder for JSONL + cursors")
    parser.add_argument(
        "--feed",
        action="append",
        help="Feed to run (repeatable): all, announcements, results, shp, itpit, pitgg, sast, pledge-events, pledge-snapshots",
    )
    parser.add_argument("--since", type=_parse_date, default=None, help="Override start cursor (YYYY-MM-DD)")
    parser.add_argument("--until", type=_parse_date, default=None, help="Window end date (YYYY-MM-DD)")
    parser.add_argument("--chunk-days", type=int, default=7, help="Max days per API window chunk")
    parser.add_argument("--cursor-inclusive", action="store_true", help="Include --since date itself (safe with dedupe)")
    parser.add_argument("--itpit-lookback-days", type=int, default=45, help="Lookback days for delayed IT-PIT batches")
    parser.add_argument("--symbol", action="append", default=None, help="Limit SHP/snapshot sweeps to specific symbols")
    parser.add_argument("--fixture-dir", default=None, help="Replay JSON responses from local fixture directory")
    parser.add_argument("--validate-only", action="store_true", help="Validate existing JSONL outputs only")
    parser.add_argument("--skip-isin-checksum", action="store_true", help="Skip ISO 6166 check digit validation (fixtures only)")
    parser.add_argument("--extract-attachments", type=int, default=0, help="Download and extract text for up to N allowlisted PDF/iXBRL attachments")
    parser.add_argument("--load-pg-prefix", default=None, help="Optional table prefix (e.g. fwd_) to load JSONL into Postgres using PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSFILE")
    parser.add_argument("--create-tables", action="store_true", help="Create target prefixed tables before loading (test DB only)")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Local JSONL mode unless --load-pg-prefix is explicitly provided")
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    if args.validate_only:
        report = validate_output_dir(out_dir, check_isin_digit=not args.skip_isin_checksum)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ok"] else 1

    if not args.universe:
        parser.error("--universe is required unless --validate-only is set")

    feeds = _selected_feeds(args.feed)
    universe = MainBoardUniverse.from_csv(args.universe, aliases_path=args.aliases)
    if args.fixture_dir:
        fetch_json = _make_fixture_fetcher(Path(args.fixture_dir))
        sleep_fn = lambda _s: None  # noqa: E731
    else:
        fetch_json = nse_forward.make_nse_fetcher()
        sleep_fn = None

    results: list[dict] = []
    for feed in feeds:
        if feed == "announcements":
            results.append(
                nse_forward.capture(
                    universe,
                    out_dir,
                    since=args.since,
                    until=args.until,
                    fetch_json=fetch_json,
                    chunk_days=args.chunk_days,
                    cursor_inclusive=args.cursor_inclusive,
                )
            )
        elif feed == "results":
            results.append(
                nse_feeds.capture_results(
                    universe,
                    out_dir,
                    since=args.since,
                    until=args.until,
                    cursor_inclusive=args.cursor_inclusive,
                    chunk_days=max(args.chunk_days, 1),
                    fetch_json=fetch_json,
                )
            )
        elif feed == "shp":
            results.append(
                nse_feeds.capture_shp(
                    universe,
                    out_dir,
                    fetch_json=fetch_json,
                    symbols=args.symbol,
                )
            )
        elif feed == "itpit":
            kw = {"sleep_fn": sleep_fn} if sleep_fn is not None else {}
            results.append(
                nse_feeds.capture_itpit(
                    universe,
                    out_dir,
                    since=args.since,
                    until=args.until,
                    lookback_days=args.itpit_lookback_days,
                    fetch_json=fetch_json,
                    **kw,
                )
            )
        elif feed == "pitgg":
            results.append(
                nse_feeds.capture_pitgg(
                    universe,
                    out_dir,
                    since=args.since,
                    until=args.until,
                    cursor_inclusive=args.cursor_inclusive,
                    chunk_days=args.chunk_days,
                    fetch_json=fetch_json,
                )
            )
        elif feed == "sast":
            kw = {"sleep_fn": sleep_fn} if sleep_fn is not None else {}
            results.append(
                nse_feeds.capture_sast(
                    universe,
                    out_dir,
                    since=args.since,
                    until=args.until,
                    cursor_inclusive=args.cursor_inclusive,
                    chunk_days=args.chunk_days,
                    fetch_json=fetch_json,
                    **kw,
                )
            )
        elif feed == "pledge_events":
            kw = {"sleep_fn": sleep_fn} if sleep_fn is not None else {}
            results.append(
                nse_feeds.capture_pledge_events(
                    universe,
                    out_dir,
                    since=args.since,
                    until=args.until,
                    cursor_inclusive=args.cursor_inclusive,
                    chunk_days=args.chunk_days,
                    fetch_json=fetch_json,
                    **kw,
                )
            )
        elif feed == "pledge_snapshots":
            results.append(
                nse_feeds.capture_pledge_snapshots(
                    universe,
                    out_dir,
                    fetch_json=fetch_json,
                    symbols=args.symbol,
                )
            )

    attachments: dict[str, dict] = {}
    if args.extract_attachments > 0 and not args.fixture_dir:
        urls: list[str] = []
        ann_path = out_dir / "nse_announcements.jsonl"
        if ann_path.exists():
            for line in ann_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                u = r.get("attachment_url")
                if u and set(r.get("trackers") or []) & {
                    "orders",
                    "government_contracts",
                    "ratings",
                    "capex",
                    "legal",
                }:
                    urls.append(u)
        res_path = out_dir / "nse_results.jsonl"
        if res_path.exists():
            for line in res_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                u = r.get("pdf_url") or r.get("primary_url")
                if r.get("is_best_for_quarter") and u:
                    urls.append(u)
        attachments = nse_attachments.fetch_and_extract(
            urls, out_dir / "attachments", max_items=args.extract_attachments
        )

    db_loaded: dict[str, int] | None = None
    if args.load_pg_prefix is not None:
        import psycopg2

        conn = psycopg2.connect(connect_timeout=10)
        try:
            db_loaded = prism_trackers_schema.load_jsonl_dir_to_pg(
                conn,
                out_dir,
                prefix=args.load_pg_prefix,
                create_tables=args.create_tables,
                attachments=attachments,
            )
        finally:
            conn.close()

    report = validate_output_dir(out_dir, check_isin_digit=not args.skip_isin_checksum)
    summary = {
        "mode": "pg_load" if db_loaded is not None else "local_jsonl_dry_run",
        "feeds": results,
        "attachments_extracted": len(attachments),
        "db_loaded": db_loaded,
        "validation": report,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
