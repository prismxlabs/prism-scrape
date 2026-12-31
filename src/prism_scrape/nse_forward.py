"""Forward capture of NSE corporate announcements, main board only.

Reads the main-board universe from a local CSV (tracker export format or NSE
EQUITY_L.csv plus optional old-ISIN alias CSV), pulls announcements across
chunked date windows, classifies each record into the 13 tracker tags, keys
each one by current ISIN plus NSE filing ID, quarantines unknown ISINs into
``unknown_isins.jsonl``, and appends new records to JSON Lines files in a local
folder. Nothing here talks to a database; loading into the tracker tables is a
separate step.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path
from typing import Callable, Iterable

from prism_scrape.nse_classify import classify_announcement
from prism_scrape.nse_feeds import QuarantineLog, date_chunks, parse_nse_dt, write_feed_cursor
from prism_scrape.nse_universe import MainBoardUniverse

ANNOUNCEMENTS_URL = "https://www.nseindia.com/api/corporate-announcements"
SNAPSHOT_DATE = dt.date(2026, 12, 31)
OUTPUT_FILE = "nse_announcements.jsonl"
CURSOR_FILE = "cursor.json"
MAIN_BOARD = "main"
_ARCHIVE_BASE = "https://nsearchives.nseindia.com/corporate/"
_BARE_FILE_RE = re.compile(r"^[\w.\-]+\.(pdf|zip|xml)$", re.I)

FetchJson = Callable[[str, dict], object]


class Universe(MainBoardUniverse):
    """ISIN lookup for main-board companies, with older ISINs folded onto current_isin."""

    def __init__(self, rows: Iterable[dict]):
        super().__init__(rows)


def _parse_when(row: dict) -> dt.datetime | None:
    for key, fmt in (("sort_date", "%Y-%m-%d %H:%M:%S"), ("an_dt", "%d-%b-%Y %H:%M:%S")):
        raw = (row.get(key) or "").strip()
        if raw:
            try:
                return dt.datetime.strptime(raw, fmt)
            except ValueError:
                continue
    parsed = parse_nse_dt(row.get("sort_date") or row.get("an_dt"))
    return parsed.replace(tzinfo=None) if parsed is not None else None


def _normalize_attachment(raw: str | None) -> str | None:
    att = (raw or "").strip()
    if att in ("", "-", "NA", "null", "None"):
        return None
    if att.startswith("http"):
        return att
    if _BARE_FILE_RE.match(att):
        return _ARCHIVE_BASE + att
    return None


def to_record(
    row: dict,
    universe: Universe,
    *,
    classify: bool = True,
    resolved_isin: str | None = None,
    resolved_via: str | None = None,
) -> dict | None:
    """One announcement as a record, or None when it is outside the main board or unusable."""
    filed_isin = (row.get("sm_isin") or "").strip().upper()
    current = resolved_isin if resolved_isin is not None else universe.current_isin(filed_isin)
    filing_id = str(row.get("seq_id") or "").strip()
    when = _parse_when(row)
    if current is None or not filing_id or when is None:
        return None
    category = (row.get("desc") or "").strip()
    summary = (row.get("attchmntText") or "").strip()
    rec = {
        "key": f"{current}:{filing_id}",
        "feed": "announcements",
        "isin": current,
        "filed_isin": filed_isin,
        "filing_id": filing_id,
        "symbol": (row.get("symbol") or "").strip().upper(),
        "company": (row.get("sm_name") or "").strip(),
        "category": category,
        "summary": summary,
        "filed_at": when.isoformat(),
        "attachment_url": _normalize_attachment(row.get("attchmntFile")),
        "source": "nse:corporate-announcements",
    }
    if resolved_via:
        rec["isin_resolved_via"] = resolved_via
    if classify:
        clf = classify_announcement(category, summary)
        rec["trackers"] = list(clf.trackers)
        rec["primary_tracker"] = clf.primary_tracker
        rec["tracker_reasons"] = dict(clf.reasons)
        rec["doc_type"] = clf.doc_type
        rec["fiscal_period"] = clf.fiscal_period
        rec["classifier_version"] = clf.classifier_version
    return rec


class JsonlSink:
    """Append-only JSON Lines output that refuses a key it has already written."""

    def __init__(self, out_dir: str | Path):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.out_dir / OUTPUT_FILE
        self.seen: set[str] = set()
        if self.path.exists():
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        self.seen.add(json.loads(line)["key"])

    def write(self, record: dict) -> bool:
        """Append the record. Returns False, writing nothing, if its key is already present."""
        if record["key"] in self.seen:
            return False
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        self.seen.add(record["key"])
        return True


def read_cursor(out_dir: str | Path, default: dt.date = SNAPSHOT_DATE) -> dt.date:
    path = Path(out_dir) / CURSOR_FILE
    if path.exists():
        return dt.date.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["since"])
    return default


def write_cursor(out_dir: str | Path, since: dt.date) -> None:
    path = Path(out_dir) / CURSOR_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"since": since.isoformat()}) + "\n", encoding="utf-8")
    write_feed_cursor(out_dir, "announcements", since)


def make_nse_fetcher(*, min_interval_s: float = 1.05, sleep_fn: Callable[[float], None] = time.sleep) -> FetchJson:
    """Build a cookie-warmed, host-throttled live fetcher for NSE JSON APIs.

    Uses curl_cffi Chrome impersonation when installed, otherwise falls back to
    the shared polite requests session. Never called in unit tests.
    """
    from prism_scrape.session import get, make_session

    try:
        import curl_cffi  # noqa: F401
        impersonate = "chrome"
    except ImportError:
        impersonate = None

    state: dict = {"session": None, "last_call": 0.0}

    def _warm():
        sess = make_session(
            "Mozilla/5.0 (X11; Linux x86_64)",
            {"Accept": "application/json", "Referer": "https://www.nseindia.com/"},
            impersonate=impersonate,
        )
        get(sess, "https://www.nseindia.com/", sleep=sleep_fn)
        state["session"] = sess
        return sess

    def _fetch(url: str, params: dict) -> object:
        sess = state["session"] or _warm()
        wait = min_interval_s - (time.monotonic() - state["last_call"])
        if wait > 0:
            sleep_fn(wait)
        state["last_call"] = time.monotonic()
        resp = get(sess, url, params=params, sleep=sleep_fn)
        if resp.status_code in (401, 403):
            sess = _warm()
            resp = get(sess, url, params=params, sleep=sleep_fn)
        return resp.json()

    return _fetch


def default_fetch_json(url: str, params: dict) -> object:
    """Live single-shot fetch through the shared polite session."""
    return make_nse_fetcher()(url, params)


def capture(
    universe: Universe,
    out_dir: str | Path,
    *,
    since: dt.date | None = None,
    until: dt.date | None = None,
    fetch_json: FetchJson = default_fetch_json,
    chunk_days: int = 7,
    cursor_inclusive: bool = False,
    classify: bool = True,
    quarantine_unknown: bool = True,
) -> dict:
    """Fetch announcements in [start, until] and append new main-board records to out_dir.

    ``since`` defaults to the saved cursor, or ``SNAPSHOT_DATE`` when absent.
    When ``cursor_inclusive`` is False (default), capture starts at ``since + 1``
    and skips filings dated on or before ``since``. When True, ``since`` itself
    is re-read safely (duplicates are refused by ``JsonlSink``).
    """
    since = since or read_cursor(out_dir)
    until = until or dt.date.today()
    start = since if cursor_inclusive else since + dt.timedelta(days=1)
    stats = {
        "feed": "announcements",
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
        "unusable": 0,
        "before_cursor": 0,
        "chunks": 0,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "cursor_inclusive": cursor_inclusive,
    }
    if start > until:
        return stats

    sink = JsonlSink(out_dir)
    quarantine = QuarantineLog(out_dir) if quarantine_unknown else None

    for w0, w1 in date_chunks(start, until, chunk_days):
        stats["chunks"] += 1
        params = {
            "index": "equities",
            "from_date": w0.strftime("%d-%m-%Y"),
            "to_date": w1.strftime("%d-%m-%Y"),
        }
        payload = fetch_json(ANNOUNCEMENTS_URL, params)
        rows = payload.get("data", []) if isinstance(payload, dict) else payload
        for row in rows or []:
            stats["fetched"] += 1
            when = _parse_when(row)
            if when is not None and (when.date() < since if cursor_inclusive else when.date() <= since):
                stats["before_cursor"] += 1
                continue
            filed_isin = (row.get("sm_isin") or "").strip().upper()
            status, cur = universe.classify_isin(filed_isin)
            resolved_via = None
            if status == "unknown":
                # NSE announcements often carry a pre-split/legacy sm_isin not in aliases.
                fb_status, fb_cur = universe.classify_symbol_or_name(
                    symbol=row.get("symbol"), company=row.get("sm_name")
                )
                if fb_status == "main" and fb_cur is not None:
                    status, cur, resolved_via = fb_status, fb_cur, "symbol_or_name_fallback"
                elif fb_status == "not_main_board":
                    status, cur = fb_status, None
            if status == "not_main_board":
                stats["not_main_board"] += 1
                continue
            if status == "unknown":
                stats["unknown_isin"] += 1
                if quarantine is not None:
                    quarantine.record(
                        feed="announcements",
                        filed_isin=filed_isin,
                        symbol=str(row.get("symbol") or ""),
                        company=str(row.get("sm_name") or ""),
                        filed_at=when.isoformat() if when else "",
                    )
                continue
            record = to_record(
                row,
                universe,
                classify=classify,
                resolved_isin=cur,
                resolved_via=resolved_via,
            )
            if record is None:
                stats["unusable"] += 1
                continue
            if sink.write(record):
                stats["written"] += 1
            else:
                stats["duplicates"] += 1
    write_cursor(out_dir, until)
    return stats
