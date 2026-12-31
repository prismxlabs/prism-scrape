"""Loader contract and offline dry-run validator for prism_trackers forward capture.

No database connections exist in this module. Once the `prism_trackers` DDL and
`/home/ubuntu/prism-trackers` loader script are available, populate a
`LoaderSchema` mapping per feed and execute `build_upsert_sql(schema, feed)`
against a caller-supplied connection.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from prism_scrape.nse_classify import TRACKER_NAMES
from prism_scrape.nse_universe import isin_is_valid

FEED_FILES: dict[str, str] = {
    "announcements": "nse_announcements.jsonl",
    "results": "nse_results.jsonl",
    "shp": "nse_shp.jsonl",
    "itpit": "nse_itpit.jsonl",
    "pitgg": "nse_pitgg.jsonl",
    "sast": "nse_sast.jsonl",
    "pledge_events": "nse_pledge_events.jsonl",
    "pledge_snapshots": "nse_pledge_snapshots.jsonl",
}

_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")
_COL_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_VALID_TRACKERS = frozenset(TRACKER_NAMES)


@dataclass(frozen=True)
class TableBinding:
    """Target Postgres table and column mapping for one forward-capture feed."""

    table: str
    dedup_column: str
    column_map: dict[str, str]  # record_field -> db_column


@dataclass(frozen=True)
class LoaderSchema:
    """Unconfigured template until `prism_trackers` DDL is supplied."""

    bindings: dict[str, TableBinding] = field(default_factory=dict)

    def is_configured(self, feed: str | None = None) -> bool:
        if feed is not None:
            return feed in self.bindings
        return bool(self.bindings)


def build_upsert_sql(schema: LoaderSchema, feed: str) -> tuple[str, list[str]]:
    """Build parameterized `INSERT ... ON CONFLICT DO NOTHING` SQL for one feed.

    Returns ``(sql, record_field_order)``. Refuses unconfigured schemas and
    non-identifier table/column names.
    """
    if feed not in schema.bindings:
        raise ValueError(
            f"LoaderSchema is not configured for feed {feed!r}; "
            "bind prism_trackers DDL before enabling DB loads"
        )
    binding = schema.bindings[feed]
    if not _IDENT_RE.match(binding.table):
        raise ValueError(f"Unsafe table identifier: {binding.table!r}")
    if not _COL_RE.match(binding.dedup_column):
        raise ValueError(f"Unsafe dedup column identifier: {binding.dedup_column!r}")
    fields = list(binding.column_map.keys())
    cols = [binding.column_map[f] for f in fields]
    if binding.dedup_column not in cols:
        raise ValueError(
            f"Dedup column {binding.dedup_column!r} must be present in column_map values"
        )
    for col in cols:
        if not _COL_RE.match(col):
            raise ValueError(f"Unsafe column identifier: {col!r}")
    placeholders = ", ".join(["%s"] * len(cols))
    col_sql = ", ".join(cols)
    sql = (
        f"INSERT INTO {binding.table} ({col_sql}) "
        f"VALUES ({placeholders}) "
        f"ON CONFLICT ({binding.dedup_column}) DO NOTHING"
    )
    return sql, fields


def validate_record(
    rec: dict,
    *,
    expected_feed: str | None = None,
    check_isin_digit: bool = True,
) -> list[str]:
    """Return list of schema-contract violations (empty list means valid)."""
    errors: list[str] = []
    for req in ("key", "isin", "filed_at", "source"):
        val = rec.get(req)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"missing_or_blank:{req}")
    isin = str(rec.get("isin") or "").strip().upper()
    if check_isin_digit and isin and not isin_is_valid(isin):
        errors.append(f"invalid_isin_check_digit:{isin}")
    if expected_feed and rec.get("feed") not in (None, expected_feed):
        errors.append(f"feed_mismatch:{rec.get('feed')}!={expected_feed}")
    trackers = rec.get("trackers")
    if trackers is not None:
        if not isinstance(trackers, list) or any(t not in _VALID_TRACKERS for t in trackers):
            errors.append(f"invalid_trackers:{trackers!r}")
    return errors


def validate_output_dir(
    out_dir: str | Path,
    *,
    check_isin_digit: bool = True,
    write_report: bool = True,
) -> dict:
    """Validate all JSONL outputs under `out_dir` without touching any database."""
    root = Path(out_dir)
    seen_keys: set[str] = set()
    feed_counts: Counter = Counter()
    tracker_counts: Counter = Counter()
    errors: list[dict] = []
    duplicates = 0
    total = 0

    for feed, filename in FEED_FILES.items():
        path = root / filename
        if not path.exists():
            continue
        with open(path, encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                total += 1
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    errors.append({"file": filename, "line": lineno, "errors": [f"bad_json:{exc}"]})
                    continue
                feed_counts[feed] += 1
                rec_errors = validate_record(
                    rec, expected_feed=feed, check_isin_digit=check_isin_digit
                )
                if rec_errors:
                    errors.append({"file": filename, "line": lineno, "key": rec.get("key"), "errors": rec_errors})
                key = str(rec.get("key") or "")
                if key:
                    if key in seen_keys:
                        duplicates += 1
                    else:
                        seen_keys.add(key)
                for tag in rec.get("trackers") or []:
                    tracker_counts[tag] += 1

    quarantine_path = root / "unknown_isins.jsonl"
    quarantined = 0
    if quarantine_path.exists():
        quarantined = sum(1 for line in quarantine_path.read_text(encoding="utf-8").splitlines() if line.strip())

    report = {
        "out_dir": str(root),
        "total_records": total,
        "unique_keys": len(seen_keys),
        "cross_file_duplicates": duplicates,
        "quarantined_unknown_issuers": quarantined,
        "error_count": len(errors),
        "errors": errors[:50],
        "by_feed": dict(sorted(feed_counts.items())),
        "by_tracker": dict(sorted(tracker_counts.items())),
        "ok": len(errors) == 0 and duplicates == 0,
    }
    if write_report:
        root.mkdir(parents=True, exist_ok=True)
        (root / "dry_run_report.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return report
