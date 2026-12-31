"""NSE main-board universe, EQUITY_L.csv parsing, and ISIN hygiene.

Supports two inputs:
1. Simple universe CSV with columns: symbol, isin, current_isin, board
   (the format exported from the tracker `company` table).
2. NSE's published EQUITY_L.csv master (with optional old->current ISIN alias
   CSV), keeping only cash-market main-board equity series (EQ, BE, BZ) and
   validating ISO 6166 check digits plus file completeness.

Every lookup classifies an identifier into one of three explicit states:
- ``main``: resolved to a main-board ``current_isin``
- ``not_main_board``: known non-main-board issuer (e.g. SME/Emerge)
- ``unknown``: absent from the universe altogether (caller must quarantine, not drop)

Pure Python, no database or network access.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

MAIN_BOARD = "main"
ALLOWED_SERIES = ("EQ", "BE", "BZ")
_SERIES_RANK = {s: i for i, s in enumerate(ALLOWED_SERIES)}
_MONTHS = {
    m: i
    for i, m in enumerate(
        ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"],
        start=1,
    )
}
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_EARLIEST_PLAUSIBLE = dt.date(1990, 1, 1)
_FUTURE_SLACK = dt.timedelta(days=30)
_MAX_SHRINK_FRACTION = 0.02

_LEGAL_TAILS = re.compile(
    r"\b(limited|ltd\.?|private|pvt\.?|india|co\.?|company|corporation|corp\.?)\b"
)
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")


def isin_is_valid(isin: str) -> bool:
    """ISO 6166 format + Luhn check digit (A=10..Z=35)."""
    code = (isin or "").strip().upper()
    if not code or not _ISIN_RE.match(code):
        return False
    digits = "".join(str(ord(c) - 55) if c.isalpha() else c for c in code)
    total, double = 0, True
    for ch in reversed(digits[:-1]):
        d = int(ch) * (2 if double else 1)
        total += d - 9 if d > 9 else d
        double = not double
    return (10 - total % 10) % 10 == int(digits[-1])


def parse_listing_date(raw: str) -> dt.date | None:
    """Locale-independent '06-OCT-2008' -> date(2008, 10, 6)."""
    if not raw:
        return None
    parts = raw.strip().upper().split("-")
    if len(parts) != 3:
        return None
    day, mon, year = parts
    if mon not in _MONTHS or not day.isdigit() or not year.isdigit():
        return None
    try:
        return dt.date(int(year), _MONTHS[mon], int(day))
    except ValueError:
        return None


def norm_company_name(name: str) -> str:
    """Normalize NSE legal names for fallback matching when a feed omits symbol."""
    text = (name or "").lower().replace("&", " and ")
    text = _NON_ALNUM.sub(" ", text)
    text = _LEGAL_TAILS.sub(" ", text)
    return " ".join(text.split())


def _num(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _int(raw: str | None) -> int | None:
    val = _num(raw)
    return int(val) if val is not None else None


def master_fact_sha(row: dict) -> str:
    payload = "|".join(
        str(row.get(k) if row.get(k) is not None else "")
        for k in (
            "exchange",
            "isin",
            "symbol",
            "company_name",
            "series",
            "listing_date",
            "face_value",
            "paid_up_value",
            "market_lot",
        )
    )
    alts = row.get("alternates")
    payload += "|" + (json.dumps(alts, sort_keys=True, default=str) if alts else "")
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _duplicate_sort_key(row: dict) -> tuple:
    return (_SERIES_RANK.get(row["series"], len(_SERIES_RANK)), row["listing_date"], row["symbol"])


@dataclass
class ParsedMaster:
    rows: list[dict] = field(default_factory=list)
    present: dict[str, dict] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=dict)
    tail_complete: bool = True


def parse_equity_master(text: str, *, today: dt.date | None = None) -> ParsedMaster:
    """Parse NSE EQUITY_L.csv into main-board cash-market rows (EQ/BE/BZ) + presence map."""
    today = today or dt.date.today()
    stats = {
        "read": 0,
        "bad_isin": 0,
        "bad_date": 0,
        "out_of_range": 0,
        "series_out_of_scope": 0,
        "duplicate_isin": 0,
        "missing_field": 0,
    }
    present: dict[str, dict] = {}
    candidates: dict[str, list[dict]] = {}
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return ParsedMaster([], {}, stats, False)
    # EQUITY_L.csv ships leading spaces on header names (" SERIES", " ISIN NUMBER").
    names = {(f or "").strip().upper(): f for f in reader.fieldnames}
    need = ["SYMBOL", "NAME OF COMPANY", "SERIES", "DATE OF LISTING", "ISIN NUMBER"]
    missing = [n for n in need if n not in names]
    if missing:
        raise ValueError(
            f"EQUITY_L.csv missing columns {missing}; header was {reader.fieldnames}"
        )

    def cell(rec: dict, label: str) -> str:
        val = rec.get(names[label])
        return val.strip() if isinstance(val, str) else ""

    last_rec = None
    for rec in reader:
        stats["read"] += 1
        last_rec = rec
        isin = cell(rec, "ISIN NUMBER").upper()
        symbol = cell(rec, "SYMBOL").upper()
        series = cell(rec, "SERIES").upper()
        if not isin or not symbol:
            stats["missing_field"] += 1
            continue
        if not isin_is_valid(isin):
            stats["bad_isin"] += 1
            continue
        in_scope = series in _SERIES_RANK
        prior = present.get(isin)
        if prior is None or (in_scope and not prior["in_scope"]):
            present[isin] = {"series": series, "in_scope": in_scope}
        if not in_scope:
            stats["series_out_of_scope"] += 1
            continue
        listing = parse_listing_date(cell(rec, "DATE OF LISTING"))
        if listing is None:
            stats["bad_date"] += 1
            continue
        if listing < _EARLIEST_PLAUSIBLE or listing > today + _FUTURE_SLACK:
            stats["out_of_range"] += 1
            continue
        candidates.setdefault(isin, []).append(
            {
                "exchange": "NSE",
                "isin": isin,
                "symbol": symbol,
                "company_name": cell(rec, "NAME OF COMPANY"),
                "series": series,
                "listing_date": listing,
                "face_value": _num(cell(rec, "FACE VALUE") if "FACE VALUE" in names else None),
                "paid_up_value": _num(
                    cell(rec, "PAID UP VALUE") if "PAID UP VALUE" in names else None
                ),
                "market_lot": _int(cell(rec, "MARKET LOT") if "MARKET LOT" in names else None),
            }
        )

    tail_complete = True
    if last_rec is not None:
        tail_complete = all(last_rec.get(names[n]) is not None for n in need) and (
            text.endswith("\n") or text.endswith("\r")
        )
    elif stats["read"] == 0:
        tail_complete = False

    rows: list[dict] = []
    for isin, group in candidates.items():
        if len(group) > 1:
            stats["duplicate_isin"] += len(group) - 1
        ordered = sorted(group, key=_duplicate_sort_key)
        winner = dict(ordered[0])
        losers = ordered[1:]
        winner["alternates"] = (
            [
                {
                    "symbol": r["symbol"],
                    "series": r["series"],
                    "listing_date": r["listing_date"].isoformat(),
                }
                for r in losers
            ]
            if losers
            else None
        )
        winner["fact_sha"] = master_fact_sha(winner)
        rows.append(winner)
    rows.sort(key=lambda r: r["isin"])
    return ParsedMaster(rows, present, stats, tail_complete)


def check_master_completeness(
    *,
    n_accepted: int,
    n_bytes: int,
    tail_complete: bool,
    prev_accepted: int | None = None,
    prev_bytes: int | None = None,
    allow_shrink: bool = False,
    max_shrink: float = _MAX_SHRINK_FRACTION,
) -> tuple[str, str | None]:
    """Guard against truncated EQUITY_L.csv downloads masquerading as delistings."""
    if not tail_complete:
        return (
            "REFUSED_INCOMPLETE",
            "body ends mid-record or lacks trailing newline (truncated response)",
        )
    if n_accepted == 0:
        return "REFUSED_INCOMPLETE", "zero accepted main-board rows"
    if prev_accepted and prev_accepted > 0 and not allow_shrink:
        shrink = (prev_accepted - n_accepted) / prev_accepted
        if shrink > max_shrink:
            return (
                "REFUSED_INCOMPLETE",
                f"row count shrank {shrink:.2%} ({prev_accepted} -> {n_accepted}, limit {max_shrink:.2%})",
            )
        if prev_bytes and prev_bytes > 0:
            byte_drop = (prev_bytes - n_bytes) / prev_bytes
            if byte_drop > max(0.05, shrink + 0.05):
                return (
                    "REFUSED_INCOMPLETE",
                    f"bytes dropped {byte_drop:.2%} while rows dropped {shrink:.2%}",
                )
    return "ACCEPTED", None


def load_aliases_csv(path: str | Path) -> list[dict]:
    """Read optional old-ISIN alias CSV with columns (isin, current_isin[, symbol, board])."""
    out: list[dict] = []
    with open(path, newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            isin = row.get("isin", "").upper()
            cur = (row.get("current_isin") or isin).upper()
            if not isin:
                continue
            out.append(
                {
                    "isin": isin,
                    "current_isin": cur,
                    "symbol": row.get("symbol", "").upper(),
                    "board": row.get("board", "").lower(),
                    "company_name": row.get("company_name") or row.get("name", ""),
                }
            )
    return out


class MainBoardUniverse:
    """ISIN / symbol / legal-name lookup for NSE main-board issuers.

    Older ISINs fold onto ``current_isin``. Non-main-board issuers stay tracked
    separately so callers distinguish ``not_main_board`` from truly ``unknown``.
    """

    def __init__(self, rows: Iterable[dict]):
        cleaned: list[dict] = []
        for r in rows:
            c = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
            isin = c.get("isin", "").upper()
            if not isin:
                continue
            cur = (c.get("current_isin") or isin).upper()
            cleaned.append(
                {
                    "isin": isin,
                    "current_isin": cur,
                    "symbol": c.get("symbol", "").upper(),
                    "board": c.get("board", "").lower(),
                    "company_name": c.get("company_name") or c.get("name") or "",
                }
            )

        boards: dict[str, str] = {}
        for r in cleaned:
            if r["isin"] == r["current_isin"] and r["board"]:
                boards[r["current_isin"]] = r["board"]

        self._current: dict[str, str] = {}
        self._non_main: set[str] = set()
        self._symbol_of: dict[str, str] = {}
        self._by_symbol: dict[str, str | None] = {}
        self._non_main_symbols: set[str] = set()
        self._by_name: dict[str, str | None] = {}

        for r in cleaned:
            cur = r["current_isin"]
            board = boards.get(cur, r["board"])
            if board != MAIN_BOARD:
                self._non_main.add(r["isin"])
                if r["symbol"]:
                    self._non_main_symbols.add(r["symbol"])
                continue
            self._current[r["isin"]] = cur
            if r["isin"] == cur:
                if r["symbol"]:
                    self._symbol_of[cur] = r["symbol"]
            if r["symbol"]:
                prev = self._by_symbol.get(r["symbol"])
                # Never resolve a colliding symbol last-wins.
                if prev is not None and prev != cur:
                    self._by_symbol[r["symbol"]] = None
                elif r["symbol"] not in self._by_symbol:
                    self._by_symbol[r["symbol"]] = cur
            if r["company_name"]:
                norm = norm_company_name(r["company_name"])
                for key in (norm, norm.replace(" ", "")):
                    if not key:
                        continue
                    prev = self._by_name.get(key)
                    if prev is not None and prev != cur:
                        self._by_name[key] = None
                    elif key not in self._by_name:
                        self._by_name[key] = cur

    @classmethod
    def from_csv(
        cls,
        path: str | Path,
        *,
        aliases_path: str | Path | None = None,
        validate_completeness: bool = True,
    ) -> "MainBoardUniverse":
        p = Path(path)
        text = p.read_text(encoding="utf-8")
        first_line = text.splitlines()[0] if text.splitlines() else ""
        header = {h.strip().upper() for h in next(csv.reader([first_line]), [])}
        rows: list[dict] = []
        if "ISIN NUMBER" in header and "SERIES" in header:
            parsed = parse_equity_master(text)
            if validate_completeness:
                verdict, reason = check_master_completeness(
                    n_accepted=len(parsed.rows),
                    n_bytes=len(text.encode("utf-8")),
                    tail_complete=parsed.tail_complete,
                )
                if verdict != "ACCEPTED":
                    raise ValueError(f"Refusing {p}: {verdict} — {reason}")
            for r in parsed.rows:
                rows.append(
                    {
                        "isin": r["isin"],
                        "current_isin": r["isin"],
                        "symbol": r["symbol"],
                        "board": MAIN_BOARD,
                        "company_name": r["company_name"],
                    }
                )
            for isin, info in parsed.present.items():
                if not info["in_scope"]:
                    rows.append(
                        {
                            "isin": isin,
                            "current_isin": isin,
                            "symbol": "",
                            "board": info["series"].lower() or "other",
                        }
                    )
        else:
            with open(p, newline="", encoding="utf-8") as fh:
                rows.extend(csv.DictReader(fh))
        if aliases_path is not None:
            rows.extend(load_aliases_csv(aliases_path))
        return cls(rows)

    def current_isin(self, isin: str) -> str | None:
        return self._current.get((isin or "").strip().upper())

    def classify_isin(self, isin: str) -> tuple[str, str | None]:
        """Return (status, current_isin) where status in {'main', 'not_main_board', 'unknown'}."""
        code = (isin or "").strip().upper()
        if not code:
            return "unknown", None
        cur = self._current.get(code)
        if cur is not None:
            return MAIN_BOARD, cur
        if code in self._non_main:
            return "not_main_board", None
        return "unknown", None

    def classify_symbol_or_name(
        self, symbol: str | None = None, company: str | None = None
    ) -> tuple[str, str | None]:
        """Resolve a feed row that omits ISIN (e.g., results, SHP, IT-PIT, SAST, pledges)."""
        sym = (symbol or "").strip().upper()
        if sym:
            if sym in self._by_symbol:
                cur = self._by_symbol[sym]
                return (MAIN_BOARD, cur) if cur is not None else ("unknown", None)
            if sym in self._non_main_symbols:
                return "not_main_board", None
        if company:
            norm = norm_company_name(company)
            for key in (norm, norm.replace(" ", "")):
                if key in self._by_name:
                    cur = self._by_name[key]
                    return (MAIN_BOARD, cur) if cur is not None else ("unknown", None)
        return "unknown", None

    def symbols(self) -> list[str]:
        return sorted(s for s in self._symbol_of.values() if s)

    def main_board_items(self) -> list[tuple[str, str]]:
        """Sorted list of (current_isin, symbol) pairs."""
        return sorted((isin, sym) for isin, sym in self._symbol_of.items())

    def __len__(self) -> int:
        return len(self._symbol_of)
