"""Forward-capture adapters for structured NSE tracker feeds (main board only).

Covers the verified NSE API surfaces (contracts documented in Data_Prism):
- Results:
    * /api/integrated-filing-results  (type=Integrated Filing- Financials, paged)
    * /api/corporates-financial-results (period=Quarterly, unpaged list)
- Ownership — Shareholding Pattern (Reg 31):
    * /api/corporate-share-holdings-master?index=equities&symbol=<SYM>
- Ownership — Insider Trading (PIT Reg 7):
    * /api/corporate-IT-PIT-Annual   (transaction-date window; brodcastDt-immune dedupe)
    * /api/corporates-pit-gg         (May-2026+ company-filed PIT XBRL index)
  (Legacy /api/corporates-pit went stale in May 2026 and is intentionally not polled.)
- Ownership — SAST Reg 29:
    * /api/corporate-sast-reg29
- Pledges — SAST Reg 31/32 events + latest-quarter level snapshot:
    * /api/corporate-pledgedata-sast3132
    * /api/corporate-pledgedata?index=equities&symbol=<SYM>

Local JSON Lines output only; nothing here connects to or writes to a database.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from prism_scrape.nse_classify import CLASSIFIER_VERSION
from prism_scrape.nse_universe import MainBoardUniverse

_API = "https://www.nseindia.com/api"
INTEGRATED_RESULTS_URL = f"{_API}/integrated-filing-results"
LEGACY_RESULTS_URL = f"{_API}/corporates-financial-results"
SHP_URL = f"{_API}/corporate-share-holdings-master"
ITPIT_URL = f"{_API}/corporate-IT-PIT-Annual"
PITGG_URL = f"{_API}/corporates-pit-gg"
SAST_URL = f"{_API}/corporate-sast-reg29"
PLEDGE_EVENTS_URL = f"{_API}/corporate-pledgedata-sast3132"
PLEDGE_SNAPSHOT_URL = f"{_API}/corporate-pledgedata"

INTEGRATED_TYPE = "Integrated Filing- Financials"
SNAPSHOT_DATE = dt.date(2026, 12, 31)
CURSORS_FILE = "cursors.json"
QUARANTINE_FILE = "unknown_isins.jsonl"

_IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
_MONTH_Q = {6: (1, 1), 9: (2, 1), 12: (3, 1), 3: (4, 0)}
_MAX_VALUE_INR = 2e12
_MAX_QTY = 2e10
_DATE_FLOOR = dt.date(2000, 1, 1)
_SHP_CLOSE_PP = 0.35
_GLITCH_ATTEMPTS = 3
_RESULTS_PAGE_SIZE = 200
_RESULTS_MAX_PAGES = 200
_RX_XBRL_ROOT = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?xbrl[\s>]")
_HTML_REQUIRED = (b"general information about company", b"nse symbol", b"isin")

FetchJson = Callable[[str, dict], object]


# ── Shared time, hash, sink, cursor, and quarantine helpers ─────────────────────
def date_chunks(start: dt.date, end: dt.date, max_days: int = 7) -> list[tuple[dt.date, dt.date]]:
    """Split inclusive [start, end] into chunks of at most `max_days` days."""
    if max_days < 1:
        raise ValueError("max_days must be >= 1")
    out: list[tuple[dt.date, dt.date]] = []
    cur = start
    while cur <= end:
        hi = min(cur + dt.timedelta(days=max_days - 1), end)
        out.append((cur, hi))
        cur = hi + dt.timedelta(days=1)
    return out


def month_windows(start: dt.date, end: dt.date) -> list[tuple[dt.date, dt.date]]:
    """Calendar-month windows covering inclusive [start, end]."""
    out: list[tuple[dt.date, dt.date]] = []
    cur = start
    while cur <= end:
        nxt = dt.date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        out.append((cur, min(nxt - dt.timedelta(days=1), end)))
        cur = nxt
    return out


def parse_nse_dt(value) -> dt.datetime | None:
    """Parse NSE IST timestamp strings into timezone-aware datetime (+05:30)."""
    text = " ".join(str(value or "").split())
    if not text or text.lower() in ("null", "none", "-"):
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
        "%d-%b-%Y",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y",
    ):
        try:
            return dt.datetime.strptime(text, fmt).replace(tzinfo=_IST)
        except ValueError:
            continue
    return None


def parse_nse_date(value) -> dt.date | None:
    parsed = parse_nse_dt(value)
    if parsed is None:
        return None
    d = parsed.date()
    return d if _DATE_FLOOR <= d <= dt.date.today() + dt.timedelta(days=366) else None


def _num(value) -> float | None:
    if value is None:
        return None
    text = str(value).replace(",", "").strip()
    if text in ("", "-", "—", "NA", "null", "None"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _clean_url(value) -> str | None:
    s = str(value or "").strip()
    if not s.startswith("http"):
        return None
    tail = s.rstrip("/").rsplit("/", 1)[-1].lower()
    if tail in ("null", "none", "-", "") or "." not in tail:
        return None
    return s


def fiscal_period_for_date(period_end: dt.date | None) -> str | None:
    """Period end -> 'QnFYyyyy' (Indian April-March FY)."""
    if period_end is None or period_end.month not in _MONTH_Q:
        return None
    q, off = _MONTH_Q[period_end.month]
    return f"Q{q}FY{period_end.year + off}"


def row_sha(row: dict, component: str = "") -> str:
    """Canonical row SHA-256 matching Data_Prism FIL-04 (volatile fields excluded)."""
    canon = {
        k: (v.strip() if isinstance(v, str) else v)
        for k, v in row.items()
        if k not in ("timeDifference", "sysTime", "timestamp", "diff")
    }
    blob = json.dumps(canon, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((component + "|" + blob).encode("utf-8")).hexdigest()


def itpit_event_key(row: dict, component: str = "") -> str:
    """IT-PIT identity excluding `brodcastDt`, which NSE re-stamps on re-dissemination."""
    return row_sha({k: v for k, v in row.items() if k != "brodcastDt"}, component)


def looks_like_result(kind: str, content: bytes) -> bool:
    """Reject Akamai/HTML error pages masquerading as results markup or PDFs."""
    if not content:
        return False
    if kind == "pdf":
        return content[:5] == b"%PDF-"
    if kind == "xml":
        return bool(_RX_XBRL_ROOT.search(content[:4096]))
    low = content[:200_000].lower()
    return all(marker in low for marker in _HTML_REQUIRED)


class KeyedJsonlSink:
    """Append-only JSON Lines sink rejecting duplicate keys within and across runs."""

    def __init__(self, path: str | Path, key_field: str = "key"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.key_field = key_field
        self.seen: set[str] = set()
        if self.path.exists():
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        self.seen.add(json.loads(line)[self.key_field])

    def write(self, record: dict) -> bool:
        key = record[self.key_field]
        if key in self.seen:
            return False
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        self.seen.add(key)
        return True


class QuarantineLog:
    """Deduplicated log of filings whose ISIN/symbol is absent from the universe CSV."""

    def __init__(self, out_dir: str | Path):
        self.sink = KeyedJsonlSink(Path(out_dir) / QUARANTINE_FILE, key_field="qkey")

    def record(
        self,
        *,
        feed: str,
        filed_isin: str = "",
        symbol: str = "",
        company: str = "",
        filed_at: str = "",
        reason: str = "unknown_issuer",
    ) -> bool:
        qkey = f"{feed}:{filed_isin.upper()}:{symbol.upper()}:{company.strip().lower()[:60]}"
        return self.sink.write(
            {
                "qkey": qkey,
                "feed": feed,
                "filed_isin": filed_isin.upper() or None,
                "symbol": symbol.upper() or None,
                "company": company.strip() or None,
                "filed_at": filed_at or None,
                "reason": reason,
            }
        )


def read_feed_cursor(out_dir: str | Path, feed: str, default: dt.date = SNAPSHOT_DATE) -> dt.date:
    path = Path(out_dir) / CURSORS_FILE
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if feed in data:
            return dt.date.fromisoformat(data[feed])
    return default


def write_feed_cursor(out_dir: str | Path, feed: str, value: dt.date) -> None:
    path = Path(out_dir) / CURSORS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data[feed] = value.isoformat()
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _extract_rows(payload: object) -> list[dict] | None:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and "data" in payload:
        return list(payload.get("data") or [])
    return None


def fetch_with_glitch_retry(
    fetch_json: FetchJson,
    url: str,
    params: dict,
    *,
    attempts: int = _GLITCH_ATTEMPTS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[dict] | None, bool, int]:
    """Retry responses repeating identical rows verbatim (NSE server paging glitch).

    Returns ``(distinct_rows_or_none, clean, repeats_seen)``.
    """
    union: dict[str, dict] = {}
    total_repeats = 0
    for attempt in range(1, max(1, attempts) + 1):
        payload = fetch_json(url, params)
        rows = _extract_rows(payload)
        if rows is None:
            if not union:
                return None, False, total_repeats
            break
        shas = [row_sha(r) for r in rows]
        for sha, r in zip(shas, rows):
            union.setdefault(sha, r)
        repeats = len(rows) - len(set(shas))
        total_repeats += repeats
        if repeats == 0:
            return list(union.values()), True, total_repeats
        if attempt < attempts:
            sleep_fn(0.0 if sleep_fn is not time.sleep else 5.0 * attempt)
    return list(union.values()), False, total_repeats


def _window_start(since: dt.date, cursor_inclusive: bool) -> dt.date:
    return since if cursor_inclusive else since + dt.timedelta(days=1)


# ── Feed 1: Financial Results (Integrated + Legacy XBRL) ────────────────────────
@dataclass(frozen=True)
class ResultCandidate:
    surface: str
    symbol: str
    seq: str
    period_end: dt.date
    basis: str
    is_revision: bool
    filed_at: dt.datetime
    audited: str | None
    primary_url: str
    pdf_url: str | None = None
    remark: str | None = None

    @property
    def fiscal_period(self) -> str | None:
        return fiscal_period_for_date(self.period_end)

    def rank(self) -> tuple:
        return (
            self.surface != "integrated",
            self.basis != "consolidated",
            self.is_revision,
            self.filed_at,
            self.seq,
        )


def parse_integrated_result(row: dict) -> ResultCandidate | None:
    if (row.get("type") or "").strip() != INTEGRATED_TYPE:
        return None
    sym = (row.get("symbol") or "").strip().upper()
    pe = parse_nse_date(row.get("qe_Date"))
    filed = (
        parse_nse_dt(row.get("broadcast_Date"))
        or parse_nse_dt(row.get("revised_Date"))
        or parse_nse_dt(row.get("creation_Date"))
    )
    url = _clean_url(row.get("ixbrl"))
    basis = (row.get("consolidated") or "").strip().lower()
    if not (sym and pe and filed and url) or basis not in ("consolidated", "standalone"):
        return None
    pdf_raw = row.get("pdf_attach")
    pdf_url = _clean_url(pdf_raw) if str(pdf_raw or "").lower().endswith(".pdf") else None
    return ResultCandidate(
        surface="integrated",
        symbol=sym,
        seq=str(row.get("seq_Id") or ""),
        period_end=pe,
        basis=basis,
        is_revision=(row.get("type_Sub") or "").strip().lower() == "revision",
        filed_at=filed,
        audited=(row.get("audited") or None),
        primary_url=url,
        pdf_url=pdf_url,
        remark=(row.get("revision_Remark") or None),
    )


def parse_legacy_result(row: dict) -> ResultCandidate | None:
    sym = (row.get("symbol") or "").strip().upper()
    if (row.get("period") or "Quarterly").strip().lower() != "quarterly":
        return None
    pe = parse_nse_date(row.get("toDate"))
    filed = parse_nse_dt(row.get("broadCastDate")) or parse_nse_dt(row.get("filingDate"))
    url = _clean_url(row.get("xbrl"))
    cons = (row.get("consolidated") or "").strip().lower()
    basis = {
        "consolidated": "consolidated",
        "non-consolidated": "standalone",
        "standalone": "standalone",
    }.get(cons)
    if not (sym and pe and filed and url and basis):
        return None
    return ResultCandidate(
        surface="legacy",
        symbol=sym,
        seq=str(row.get("seqNumber") or ""),
        period_end=pe,
        basis=basis,
        is_revision=False,
        filed_at=filed,
        audited=(row.get("audited") or None),
        primary_url=url,
    )


def select_results(
    candidates: Iterable[ResultCandidate], start: dt.date, end: dt.date
) -> dict[tuple[str, dt.date], list[ResultCandidate]]:
    """Group in-window candidates by (symbol, period_end), ranked best-first."""
    groups: dict[tuple[str, dt.date], dict[tuple[str, str], ResultCandidate]] = {}
    for c in candidates:
        if c is None or not (start <= c.filed_at.date() <= end):
            continue
        groups.setdefault((c.symbol, c.period_end), {})[(c.surface, c.seq)] = c
    return {k: sorted(v.values(), key=ResultCandidate.rank) for k, v in groups.items()}


def capture_results(
    universe: MainBoardUniverse,
    out_dir: str | Path,
    *,
    since: dt.date | None = None,
    until: dt.date | None = None,
    cursor_inclusive: bool = False,
    chunk_days: int = 31,
    fetch_json: FetchJson,
) -> dict:
    """Capture integrated + legacy quarterly financial results into nse_results.jsonl."""
    since = since or read_feed_cursor(out_dir, "results")
    until = until or dt.date.today()
    start = _window_start(since, cursor_inclusive)
    stats = {
        "feed": "results",
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
        "unusable": 0,
        "since": since.isoformat(),
        "until": until.isoformat(),
    }
    if start > until:
        return stats

    raw_cands: list[ResultCandidate] = []
    for w0, w1 in date_chunks(start, until, chunk_days):
        total = None
        seen_ids: set[str] = set()
        for page in range(1, _RESULTS_MAX_PAGES + 1):
            params = {
                "index": "equities",
                "from_date": w0.strftime("%d-%m-%Y"),
                "to_date": w1.strftime("%d-%m-%Y"),
                "type": INTEGRATED_TYPE,
                "page": page,
                "size": _RESULTS_PAGE_SIZE,
            }
            payload = fetch_json(INTEGRATED_RESULTS_URL, params)
            rows = _extract_rows(payload) or []
            if isinstance(payload, dict) and payload.get("totalCount"):
                total = max(total or 0, int(payload["totalCount"]))
            if not rows:
                break
            new_on_page = 0
            for r in rows:
                stats["fetched"] += 1
                sid = str(r.get("seq_Id") or "")
                if sid and sid in seen_ids:
                    continue
                if sid:
                    seen_ids.add(sid)
                new_on_page += 1
                c = parse_integrated_result(r)
                if c is None:
                    stats["unusable"] += 1
                else:
                    raw_cands.append(c)
            if new_on_page == 0 or len(rows) < _RESULTS_PAGE_SIZE or (total is not None and len(seen_ids) >= total):
                break

        leg_payload = fetch_json(
            LEGACY_RESULTS_URL,
            {
                "index": "equities",
                "period": "Quarterly",
                "from_date": w0.strftime("%d-%m-%Y"),
                "to_date": w1.strftime("%d-%m-%Y"),
            },
        )
        for r in _extract_rows(leg_payload) or []:
            stats["fetched"] += 1
            c = parse_legacy_result(r)
            if c is None:
                stats["unusable"] += 1
            else:
                raw_cands.append(c)

    sink = KeyedJsonlSink(Path(out_dir) / "nse_results.jsonl")
    quarantine = QuarantineLog(out_dir)
    grouped = select_results(raw_cands, start, until)
    for (_sym, _pe), cands in sorted(grouped.items()):
        for rank_idx, c in enumerate(cands):
            status, current = universe.classify_symbol_or_name(symbol=c.symbol)
            if status == "not_main_board":
                stats["not_main_board"] += 1
                continue
            if status != "main" or current is None:
                stats["unknown_isin"] += 1
                quarantine.record(
                    feed="results", symbol=c.symbol, filed_at=c.filed_at.isoformat()
                )
                continue
            seq_key = c.seq or row_sha({"url": c.primary_url, "pe": c.period_end.isoformat()})[:16]
            rec = {
                "key": f"results:{current}:{c.surface}:{seq_key}",
                "feed": "results",
                "isin": current,
                "symbol": c.symbol,
                "surface": c.surface,
                "seq_id": c.seq or None,
                "period_end": c.period_end.isoformat(),
                "fiscal_period": c.fiscal_period,
                "basis": c.basis,
                "is_revision": c.is_revision,
                "audited": c.audited,
                "filed_at": c.filed_at.isoformat(),
                "primary_url": c.primary_url,
                "pdf_url": c.pdf_url,
                "remark": c.remark,
                "quarter_rank": rank_idx,
                "is_best_for_quarter": rank_idx == 0,
                "trackers": ["results"],
                "primary_tracker": "results",
                "classifier_version": CLASSIFIER_VERSION,
                "source": f"nse:{'integrated-filing-results' if c.surface == 'integrated' else 'corporates-financial-results'}",
            }
            if sink.write(rec):
                stats["written"] += 1
            else:
                stats["duplicates"] += 1
    write_feed_cursor(out_dir, "results", until)
    return stats


# ── Feed 2: Shareholding Pattern (Reg 31 summary rows only) ─────────────────────
def parse_shp_row(row: dict) -> dict:
    """Validate and parse one NSE shareholding summary row (no double-counted holders)."""
    period = parse_nse_date(row.get("date"))
    if period is None:
        raise ValueError(f"invalid SHP date {row.get('date')!r}")
    promoter = _num(row.get("pr_and_prgrp"))
    public = _num(row.get("public_val"))
    trust = _num(row.get("employeeTrusts"))
    for val in (promoter, public, trust):
        if val is not None and not (0.0 <= val <= 100.0):
            raise ValueError(f"SHP pct out of [0,100]: {val}")
    parts = [v for v in (promoter, public, trust) if v is not None]
    if len(parts) < 2:
        raise ValueError("SHP row missing promoter or public summary percentage")
    total = sum(parts)
    if abs(total - 100.0) > _SHP_CLOSE_PP:
        raise ValueError(f"SHP summary parts sum to {total:.4f}, expected ~100")
    return {
        "period_end": period,
        "promoter_pct": round(promoter, 4) if promoter is not None else None,
        "public_pct": round(public, 4) if public is not None else None,
        "employee_trust_pct": round(trust, 4) if trust is not None else None,
        "revised": str(row.get("revisedData") or "").strip().upper() == "Y",
        "symbol": (row.get("symbol") or "").strip().upper(),
    }


def capture_shp(
    universe: MainBoardUniverse,
    out_dir: str | Path,
    *,
    fetch_json: FetchJson,
    symbols: list[str] | None = None,
) -> dict:
    """Capture summary shareholding quarters for main-board symbols."""
    stats = {
        "feed": "shp",
        "symbols_queried": 0,
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "rejected_validation": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
    }
    sink = KeyedJsonlSink(Path(out_dir) / "nse_shp.jsonl")
    quarantine = QuarantineLog(out_dir)
    target_syms = symbols if symbols is not None else universe.symbols()
    for sym in target_syms:
        sym_u = sym.strip().upper()
        status, current = universe.classify_symbol_or_name(symbol=sym_u)
        if status == "not_main_board":
            stats["not_main_board"] += 1
            continue
        if status != "main" or current is None:
            stats["unknown_isin"] += 1
            quarantine.record(feed="shp", symbol=sym_u)
            continue
        stats["symbols_queried"] += 1
        payload = fetch_json(SHP_URL, {"index": "equities", "symbol": sym_u})
        rows = _extract_rows(payload) or []
        for raw in rows:
            stats["fetched"] += 1
            try:
                parsed = parse_shp_row(raw)
            except ValueError:
                stats["rejected_validation"] += 1
                continue
            tag = "rev" if parsed["revised"] else "orig"
            key = f"shp:{current}:{parsed['period_end'].isoformat()}:{tag}"
            rec = {
                "key": key,
                "feed": "shp",
                "isin": current,
                "symbol": parsed["symbol"] or sym_u,
                "period_end": parsed["period_end"].isoformat(),
                "fiscal_period": fiscal_period_for_date(parsed["period_end"]),
                "promoter_pct": parsed["promoter_pct"],
                "public_pct": parsed["public_pct"],
                "employee_trust_pct": parsed["employee_trust_pct"],
                "revised": parsed["revised"],
                "filed_at": parsed["period_end"].isoformat(),
                "trackers": ["ownership"],
                "primary_tracker": "ownership",
                "source": "nse:corporate-share-holdings-master",
            }
            if sink.write(rec):
                stats["written"] += 1
            else:
                stats["duplicates"] += 1
    return stats


# ── Feed 3A: Insider Trading IT-PIT-Annual (transaction-date window) ────────────
def _bounded_trade(qty: float | None, value: float | None) -> bool:
    if qty is not None and not (0.0 <= qty <= _MAX_QTY):
        return False
    if value is not None and not (0.0 <= value <= _MAX_VALUE_INR):
        return False
    return True


def capture_itpit(
    universe: MainBoardUniverse,
    out_dir: str | Path,
    *,
    since: dt.date | None = None,
    until: dt.date | None = None,
    lookback_days: int = 45,
    fetch_json: FetchJson,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Capture IT-PIT-Annual components with re-broadcast-immune event_key dedupe."""
    since = since or read_feed_cursor(out_dir, "itpit")
    until = until or dt.date.today()
    # NSE publishes IT-PIT batches 8-30 days after the trade date.
    lo = min(since, until - dt.timedelta(days=lookback_days))
    stats = {
        "feed": "itpit",
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
        "unusable": 0,
        "glitch_repeats": 0,
        "since": lo.isoformat(),
        "until": until.isoformat(),
    }
    if lo > until:
        return stats
    sink = KeyedJsonlSink(Path(out_dir) / "nse_itpit.jsonl")
    quarantine = QuarantineLog(out_dir)
    all_clean = True
    for w0, w1 in month_windows(lo, until):
        rows, clean, repeats = fetch_with_glitch_retry(
            fetch_json,
            ITPIT_URL,
            {
                "index": "equities",
                "from_date": w0.strftime("%d-%m-%Y"),
                "to_date": w1.strftime("%d-%m-%Y"),
            },
            sleep_fn=sleep_fn,
        )
        stats["glitch_repeats"] += repeats
        if not clean or rows is None:
            all_clean = False
        for row in rows or []:
            stats["fetched"] += 1
            bcast = parse_nse_dt(row.get("brodcastDt"))
            t_from = parse_nse_date(row.get("fromDtAllotment"))
            t_to = parse_nse_date(row.get("toDtAllotment")) or t_from
            status, current = universe.classify_symbol_or_name(
                symbol=row.get("symbol"), company=row.get("companyName")
            )
            if status == "not_main_board":
                stats["not_main_board"] += 1
                continue
            if status != "main" or current is None:
                stats["unknown_isin"] += 1
                quarantine.record(
                    feed="itpit",
                    symbol=str(row.get("symbol") or ""),
                    company=str(row.get("companyName") or ""),
                    filed_at=bcast.isoformat() if bcast else "",
                )
                continue
            trade_date = t_to or (bcast.date() if bcast else None)
            if trade_date is None:
                stats["unusable"] += 1
                continue
            day_holding = _num(row.get("noSharesAcquisition"))
            if day_holding is not None and not (0.0 <= day_holding <= _MAX_QTY):
                day_holding = None
            comps = []
            for tag, qk, vk in (
                ("buy", "buyNoOfShares", "buyValueSecurities"),
                ("sell", "saleNoOfShares", "saleValueSecurities"),
                ("pledge", "pledgeNoOfShares", "pledgeValueSecurities"),
            ):
                q, v = _num(row.get(qk)), _num(row.get(vk))
                if (q or 0) > 0 or (v or 0) > 0:
                    comps.append((tag, q, v))
            if not comps:
                stats["unusable"] += 1
                continue
            for tag, q, v in comps:
                if not _bounded_trade(q, v):
                    stats["unusable"] += 1
                    continue
                ekey = itpit_event_key(row, tag)
                rec = {
                    "key": f"itpit:{ekey}",
                    "event_key": ekey,
                    "feed": "itpit",
                    "isin": current,
                    "symbol": str(row.get("symbol") or "").strip().upper() or None,
                    "company": str(row.get("companyName") or "").strip() or None,
                    "person_name": str(row.get("promoterName") or "").strip()[:300] or None,
                    "person_category": row.get("categoryPromoter"),
                    "security_type": row.get("type"),
                    "txn_type": tag,
                    "quantity": q,
                    "value_inr": v,
                    "day_holding_shares": day_holding,
                    "txn_from": t_from.isoformat() if t_from else None,
                    "txn_to": trade_date.isoformat(),
                    "broadcast_at": bcast.isoformat() if bcast else None,
                    "filed_at": (bcast.isoformat() if bcast else trade_date.isoformat()),
                    "trackers": ["ownership"] + (["pledges"] if tag == "pledge" else []),
                    "primary_tracker": "ownership",
                    "source": "nse:corporate-IT-PIT-Annual",
                }
                if sink.write(rec):
                    stats["written"] += 1
                else:
                    stats["duplicates"] += 1
    if all_clean:
        write_feed_cursor(out_dir, "itpit", until)
    stats["cursor_advanced"] = all_clean
    return stats


# ── Feed 3B: Insider Trading Filing Index (PIT-GG, May 2026+) ───────────────────
def capture_pitgg(
    universe: MainBoardUniverse,
    out_dir: str | Path,
    *,
    since: dt.date | None = None,
    until: dt.date | None = None,
    cursor_inclusive: bool = False,
    chunk_days: int = 7,
    fetch_json: FetchJson,
) -> dict:
    """Capture May-2026+ company-filed PIT XBRL filing index (`equities` only)."""
    since = since or read_feed_cursor(out_dir, "pitgg")
    until = until or dt.date.today()
    start = _window_start(since, cursor_inclusive)
    stats = {
        "feed": "pitgg",
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
        "unusable": 0,
        "since": since.isoformat(),
        "until": until.isoformat(),
    }
    if start > until:
        return stats
    sink = KeyedJsonlSink(Path(out_dir) / "nse_pitgg.jsonl")
    quarantine = QuarantineLog(out_dir)
    for w0, w1 in date_chunks(start, until, chunk_days):
        payload = fetch_json(
            PITGG_URL,
            {
                "index": "equities",
                "from_date": w0.strftime("%d-%m-%Y"),
                "to_date": w1.strftime("%d-%m-%Y"),
            },
        )
        for row in _extract_rows(payload) or []:
            stats["fetched"] += 1
            app_id = str(row.get("appId") or "").strip()
            bcast = parse_nse_dt(row.get("broadcastDateTime"))
            xml_url = _clean_url(row.get("xmlFileName"))
            if not app_id or bcast is None:
                stats["unusable"] += 1
                continue
            if not cursor_inclusive and bcast.date() <= since:
                continue
            isin_hint = str(row.get("isin") or "").strip().upper()
            if isin_hint:
                status, current = universe.classify_isin(isin_hint)
            else:
                status, current = universe.classify_symbol_or_name(
                    symbol=row.get("symbol"), company=row.get("companyName") or row.get("company")
                )
            if status == "not_main_board":
                stats["not_main_board"] += 1
                continue
            if status != "main" or current is None:
                stats["unknown_isin"] += 1
                quarantine.record(
                    feed="pitgg",
                    filed_isin=isin_hint,
                    symbol=str(row.get("symbol") or ""),
                    company=str(row.get("companyName") or row.get("company") or ""),
                    filed_at=bcast.isoformat(),
                )
                continue
            rec = {
                "key": f"pitgg:{app_id}",
                "feed": "pitgg",
                "app_id": app_id,
                "isin": current,
                "filed_isin": isin_hint or None,
                "symbol": str(row.get("symbol") or "").strip().upper() or None,
                "submission": row.get("typeOfSubmission"),
                "prev_app_id": str(row.get("prevAppId") or "").strip() or None,
                "revision_remark": row.get("revisionRemark"),
                "xml_url": xml_url,
                "filed_at": bcast.isoformat(),
                "trackers": ["ownership"],
                "primary_tracker": "ownership",
                "source": "nse:corporates-pit-gg",
            }
            if sink.write(rec):
                stats["written"] += 1
            else:
                stats["duplicates"] += 1
    write_feed_cursor(out_dir, "pitgg", until)
    return stats


# ── Feed 4: SAST Reg 29 ─────────────────────────────────────────────────────────
def capture_sast(
    universe: MainBoardUniverse,
    out_dir: str | Path,
    *,
    since: dt.date | None = None,
    until: dt.date | None = None,
    cursor_inclusive: bool = False,
    chunk_days: int = 7,
    fetch_json: FetchJson,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    since = since or read_feed_cursor(out_dir, "sast")
    until = until or dt.date.today()
    start = _window_start(since, cursor_inclusive)
    stats = {
        "feed": "sast",
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
        "unusable": 0,
        "glitch_repeats": 0,
        "since": since.isoformat(),
        "until": until.isoformat(),
    }
    if start > until:
        return stats
    sink = KeyedJsonlSink(Path(out_dir) / "nse_sast.jsonl")
    quarantine = QuarantineLog(out_dir)
    all_clean = True
    for w0, w1 in date_chunks(start, until, chunk_days):
        rows, clean, repeats = fetch_with_glitch_retry(
            fetch_json,
            SAST_URL,
            {
                "index": "equities",
                "from_date": w0.strftime("%d-%m-%Y"),
                "to_date": w1.strftime("%d-%m-%Y"),
            },
            sleep_fn=sleep_fn,
        )
        stats["glitch_repeats"] += repeats
        if not clean or rows is None:
            all_clean = False
        for row in rows or []:
            stats["fetched"] += 1
            bcast = parse_nse_dt(row.get("timestamp")) or parse_nse_dt(row.get("time"))
            period = str(row.get("acquirerDate") or "")
            parts = re.split(r"\s+to\s+", period, flags=re.I)
            t_from = parse_nse_date(parts[0]) if parts else None
            t_to = parse_nse_date(parts[-1]) if parts else None
            if t_to is None:
                t_to = bcast.date() if bcast else None
            if t_to is None:
                stats["unusable"] += 1
                continue
            status, current = universe.classify_symbol_or_name(
                symbol=row.get("symbol"), company=row.get("company")
            )
            if status == "not_main_board":
                stats["not_main_board"] += 1
                continue
            if status != "main" or current is None:
                stats["unknown_isin"] += 1
                quarantine.record(
                    feed="sast",
                    symbol=str(row.get("symbol") or ""),
                    company=str(row.get("company") or ""),
                    filed_at=bcast.isoformat() if bcast else t_to.isoformat(),
                )
                continue
            sh_acq, sh_sale = _num(row.get("noOfShareAcq")), _num(row.get("noOfShareSale"))
            if (sh_acq or 0) > _MAX_QTY or (sh_sale or 0) > _MAX_QTY:
                stats["unusable"] += 1
                continue
            sha = row_sha(row)
            reg_type = str(row.get("regType") or "").strip()
            trackers = ["ownership"]
            if "open offer" in reg_type.lower() or "takeover" in reg_type.lower():
                trackers.append("ma")
            rec = {
                "key": f"sast:{sha}",
                "feed": "sast",
                "isin": current,
                "symbol": str(row.get("symbol") or "").strip().upper() or None,
                "company": str(row.get("company") or "").strip() or None,
                "application_no": str(row.get("application_no") or "").strip() or None,
                "acquirer_name": str(row.get("acquirerName") or "").strip()[:300] or None,
                "reg_type": reg_type or None,
                "acq_sale_type": row.get("acqSaleType"),
                "acq_mode": row.get("acquisitionMode"),
                "is_promoter": {"Y": True, "N": False}.get(str(row.get("promoterType") or "").strip().upper()),
                "shares_acq": sh_acq,
                "shares_sale": sh_sale,
                "shares_after": _num(row.get("noOfShareAft")),
                "pct_acq": _num(row.get("totAcqShare")),
                "pct_acq_diluted": _num(row.get("totAcqDiluted")),
                "pct_sale": _num(row.get("totSaleShare")),
                "pct_sale_diluted": _num(row.get("totSaleDiluted")),
                "pct_after": _num(row.get("totAftShare")),
                "pct_after_diluted": _num(row.get("totAftDiluted")),
                "txn_from": t_from.isoformat() if t_from else None,
                "txn_to": t_to.isoformat(),
                "filed_at": (bcast.isoformat() if bcast else t_to.isoformat()),
                # NSE spells this field 'attachement'.
                "attachment_url": _clean_url(row.get("attachement")),
                "trackers": trackers,
                "primary_tracker": "ownership",
                "source": "nse:corporate-sast-reg29",
            }
            if sink.write(rec):
                stats["written"] += 1
            else:
                stats["duplicates"] += 1
    if all_clean:
        write_feed_cursor(out_dir, "sast", until)
    stats["cursor_advanced"] = all_clean
    return stats


# ── Feed 5: Pledges (SAST Reg 31/32 events + latest-quarter level snapshot) ─────
def capture_pledge_events(
    universe: MainBoardUniverse,
    out_dir: str | Path,
    *,
    since: dt.date | None = None,
    until: dt.date | None = None,
    cursor_inclusive: bool = False,
    chunk_days: int = 7,
    fetch_json: FetchJson,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    since = since or read_feed_cursor(out_dir, "pledge_events")
    until = until or dt.date.today()
    start = _window_start(since, cursor_inclusive)
    stats = {
        "feed": "pledge_events",
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
        "unusable": 0,
        "glitch_repeats": 0,
        "since": since.isoformat(),
        "until": until.isoformat(),
    }
    if start > until:
        return stats
    sink = KeyedJsonlSink(Path(out_dir) / "nse_pledge_events.jsonl")
    quarantine = QuarantineLog(out_dir)
    all_clean = True
    for w0, w1 in date_chunks(start, until, chunk_days):
        rows, clean, repeats = fetch_with_glitch_retry(
            fetch_json,
            PLEDGE_EVENTS_URL,
            {
                "index": "equities",
                "from_date": w0.strftime("%d-%m-%Y"),
                "to_date": w1.strftime("%d-%m-%Y"),
            },
            sleep_fn=sleep_fn,
        )
        stats["glitch_repeats"] += repeats
        if not clean or rows is None:
            all_clean = False
        for row in rows or []:
            stats["fetched"] += 1
            ev = str(row.get("eventDate") or "")
            parts = re.split(r"\s+-\s+", ev)
            e_from = parse_nse_date(row.get("eventDetailsFromDate")) or (
                parse_nse_date(parts[0]) if parts else None
            )
            e_to = parse_nse_date(row.get("eventDetailsToDate")) or (
                parse_nse_date(parts[-1]) if parts else None
            )
            reported = parse_nse_date(row.get("reportingDate"))
            bcast = parse_nse_dt(row.get("broadcastdate"))
            if e_to is None:
                e_to = reported or (bcast.date() if bcast else None)
            if e_to is None:
                stats["unusable"] += 1
                continue
            pcts = [
                _num(row.get(k))
                for k in (
                    "eventDetailsPerc",
                    "encumbPerc",
                    "postEventHoldingPerc",
                    "preeventHoldingPerc",
                )
            ]
            if any(p is not None and not (0.0 <= p <= 100.0) for p in pcts):
                stats["unusable"] += 1
                continue
            status, current = universe.classify_symbol_or_name(
                symbol=row.get("symbol"), company=row.get("companyName")
            )
            if status == "not_main_board":
                stats["not_main_board"] += 1
                continue
            if status != "main" or current is None:
                stats["unknown_isin"] += 1
                quarantine.record(
                    feed="pledge_events",
                    symbol=str(row.get("symbol") or ""),
                    company=str(row.get("companyName") or ""),
                    filed_at=bcast.isoformat() if bcast else e_to.isoformat(),
                )
                continue
            sha = row_sha(row)
            rec = {
                "key": f"pledge_event:{sha}",
                "feed": "pledge_events",
                "isin": current,
                "symbol": str(row.get("symbol") or "").strip().upper() or None,
                "company": str(row.get("companyName") or "").strip() or None,
                "seq_id": str(row.get("seqId") or "").strip() or None,
                "promoter_name": str(row.get("promoterName") or "").strip()[:300] or None,
                "event_type": row.get("eventDetailsType"),
                "encumbrance_kind": row.get("eventDetailsTypeEncumb"),
                "event_shares": _num(row.get("eventDetailsHolding")),
                "event_pct": pcts[0],
                "counterparty": str(row.get("eventDetailsEntity") or "").strip()[:300] or None,
                "encumbered_pre_shares": _num(row.get("encumbHolding")),
                "encumbered_pre_pct": pcts[1],
                "encumbered_post_shares": _num(row.get("postEventHolding")),
                "encumbered_post_pct": pcts[2],
                "promoter_holding_shares": _num(row.get("preeventHolding")),
                "promoter_holding_pct": pcts[3],
                "event_from": e_from.isoformat() if e_from else None,
                "event_to": e_to.isoformat(),
                "reported_on": reported.isoformat() if reported else None,
                "filed_at": (bcast.isoformat() if bcast else e_to.isoformat()),
                "attachment_url": _clean_url(row.get("attachment")),
                "trackers": ["pledges"],
                "primary_tracker": "pledges",
                "source": "nse:corporate-pledgedata-sast3132",
            }
            if sink.write(rec):
                stats["written"] += 1
            else:
                stats["duplicates"] += 1
    if all_clean:
        write_feed_cursor(out_dir, "pledge_events", until)
    stats["cursor_advanced"] = all_clean
    return stats


def capture_pledge_snapshots(
    universe: MainBoardUniverse,
    out_dir: str | Path,
    *,
    fetch_json: FetchJson,
    symbols: list[str] | None = None,
    captured_on: dt.date | None = None,
) -> dict:
    """Capture latest-quarter promoter pledge level snapshot (accrues forward)."""
    cap_date = captured_on or dt.date.today()
    stats = {
        "feed": "pledge_snapshots",
        "symbols_queried": 0,
        "fetched": 0,
        "written": 0,
        "duplicates": 0,
        "empty": 0,
        "unusable": 0,
        "not_main_board": 0,
        "unknown_isin": 0,
    }
    sink = KeyedJsonlSink(Path(out_dir) / "nse_pledge_snapshots.jsonl")
    quarantine = QuarantineLog(out_dir)
    target_syms = symbols if symbols is not None else universe.symbols()
    for sym in target_syms:
        sym_u = sym.strip().upper()
        status, current = universe.classify_symbol_or_name(symbol=sym_u)
        if status == "not_main_board":
            stats["not_main_board"] += 1
            continue
        if status != "main" or current is None:
            stats["unknown_isin"] += 1
            quarantine.record(feed="pledge_snapshots", symbol=sym_u)
            continue
        stats["symbols_queried"] += 1
        payload = fetch_json(PLEDGE_SNAPSHOT_URL, {"index": "equities", "symbol": sym_u})
        rows = _extract_rows(payload) or []
        if not rows:
            stats["empty"] += 1
            continue
        stats["fetched"] += 1
        row = rows[0]
        shp = parse_nse_date(row.get("shp"))
        prom = _num(row.get("percPromoterShares"))
        total = _num(row.get("percSharesPledged"))
        prom_holding = _num(row.get("percPromoterHolding"))
        if shp is None or (prom is not None and not (0.0 <= prom <= 100.0)) or (
            total is not None and not (0.0 <= total <= 100.0)
        ) or (prom_holding is not None and not (0.0 <= prom_holding <= 100.0)):
            stats["unusable"] += 1
            continue
        prom_s = "" if prom is None else f"{prom:.4f}"
        tot_s = "" if total is None else f"{total:.4f}"
        rec = {
            "key": f"pledge_snapshot:{current}:{shp.isoformat()}:{prom_s}:{tot_s}",
            "feed": "pledge_snapshots",
            "isin": current,
            "symbol": sym_u,
            "shp_date": shp.isoformat(),
            "fiscal_period": fiscal_period_for_date(shp),
            "promoter_pledge_pct": prom,
            "total_pledged_pct": total,
            "promoter_holding_pct": prom_holding,
            "captured_on": cap_date.isoformat(),
            "filed_at": shp.isoformat(),
            "trackers": ["pledges"],
            "primary_tracker": "pledges",
            "source": "nse:corporate-pledgedata",
        }
        if sink.write(rec):
            stats["written"] += 1
        else:
            stats["duplicates"] += 1
    return stats
