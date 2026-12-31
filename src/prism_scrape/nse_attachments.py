"""Polite attachment downloader, text extractor, and field parsers for NSE filings.

Downloads PDF / HTML (iXBRL) / XML attachments from allowlisted exchange hosts,
extracts readable text via PyMuPDF / HTML parsing, caches results locally by URL
SHA-256, and extracts high-confidence structured values (order value in Cr,
credit rating/agency/outlook/action with ESG veto, legal amount in Cr, capex
in Cr). Unknown or ambiguous fields stay ``None``.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from prism_scrape.nse_feeds import looks_like_result

ALLOWED_HOSTS = frozenset(
    {
        "nsearchives.nseindia.com",
        "nsearchives.nseindia.in",
        "www.nseindia.com",
        "www.nseindia.in",
        "www.bseindia.com",
        "archives.nseindia.com",
        "archives.nseindia.in",
    }
)
MAX_BYTES = 20_000_000

# ── High-confidence numeric & rating extractors ─────────────────────────────────
_AMT_RX = re.compile(
    r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(crores?|crs?|cr\.?|lakhs?|lacs?|millions?|mn)\b",
    re.I,
)
_ESG_VETO = re.compile(
    r"(?:sub|subject)[^.]{0,120}\bESG\b|\bESG\s+rating(?!\s*s?\s*(?:issues|factors))|"
    r"\b(?:ICRA|CARE|CRISIL)\s+ESG\s+ratings?\b",
    re.I,
)
_LONG = r"(?:AAA|AA|A|BBB|BB|B|CCC|CC|C|D)"
_SHORT = r"(?:A1|A2|A3|A4|D)"
_SCALE = r"(?:" + _SHORT + r"|" + _LONG + r")"
_NOTCH = r"(?:\s?[+-])?"


def _agency_rx(prefix: str) -> re.Pattern[str]:
    return re.compile(prefix + r"\s*(" + _SCALE + _NOTCH + r")(?![A-Za-z0-9])", re.I)


_AGENCY_PATTERNS = (
    ("ICRA", _agency_rx(r"\[\s*ICRA\s*[\]J]")),
    ("ICRA", _agency_rx(r"\bICRA")),
    ("CRISIL", _agency_rx(r"\bCRISIL")),
    ("CARE", _agency_rx(r"\bCARE")),
    ("India Ratings", _agency_rx(r"\bIND\b")),
    ("Acuite", _agency_rx(r"\bACUITE")),
    ("Brickwork", _agency_rx(r"\bBWR")),
    ("Infomerics", _agency_rx(r"\bIVR")),
)
_OUTLOOK_RX = re.compile(r"\b(Stable|Positive|Negative|Developing)\b", re.I)
_WATCH_OFF_RX = re.compile(
    r"\b(?:off|removed?\s+from|out\s+of)\b[^.]{0,40}\b(?:credit|rating)s?\s*watch\b", re.I
)
_RATING_ACTIONS = (
    ("Downgrade", re.compile(r"\bdown[- ]?grad(?:e|es|ed|ation|ing)\b|revision downward", re.I)),
    ("Upgrade", re.compile(r"\bup[- ]?grad(?:e|es|ed|ation|ing)\b", re.I)),
    ("Withdrawn", re.compile(r"\bwithdraw(?:n|al|ed|s)\b", re.I)),
    ("Credit watch", re.compile(r"\b(?:credit|rating)s?\s*watch\b", re.I)),
    ("Reaffirm", re.compile(r"\b(?:re-?affirm(?:ed|ation|ing|s)?|affirm(?:ed|ing|s))\b", re.I)),
    ("Assigned", re.compile(r"\bassign(?:ed|ment|s)\b", re.I)),
)
_DELIVERY_MONTHS_RX = re.compile(r"\b(\d{1,3})\s*(months?|years?)\b", re.I)


def extract_amount_cr(text: str) -> float | None:
    """Extract first Rs/INR amount converted to INR crore (None if absent/implausible)."""
    if not text:
        return None
    m = _AMT_RX.search(text)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    unit = m.group(2).lower()
    if unit.startswith(("cr",)):
        cr = val
    elif unit.startswith(("lakh", "lac")):
        cr = val / 100.0
    elif unit.startswith(("million", "mn")):
        cr = val / 10.0
    else:
        return None
    if cr <= 0 or cr > 1_000_000:
        return None
    return round(cr, 4)


def extract_delivery_months(text: str) -> int | None:
    if not text:
        return None
    m = _DELIVERY_MONTHS_RX.search(text)
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2).lower()
    months = n * 12 if unit.startswith("year") else n
    return months if 1 <= months <= 240 else None


def extract_credit_rating(text: str) -> dict:
    """Extract agency, rating symbol, outlook, and explicit action (ESG vetoed)."""
    if not text or _ESG_VETO.search(text[:1000]):
        return {}
    out: dict = {}
    for agency, rx in _AGENCY_PATTERNS:
        m = rx.search(text[:4000])
        if m:
            sym = re.sub(r"\s+", "", m.group(1).upper())
            out["agency"] = agency
            out["grade"] = sym
            out["rating"] = f"{agency} {sym}"
            break
    om = _OUTLOOK_RX.search(text[:2500])
    if om:
        out["outlook"] = om.group(1).capitalize()
    window = text[:1200]
    watch_off = bool(_WATCH_OFF_RX.search(window))
    for label, rx in _RATING_ACTIONS:
        if label == "Credit watch" and watch_off:
            continue
        if rx.search(window):
            out["action"] = label
            break
    return out


def extract_text_from_bytes(content: bytes, url: str) -> tuple[str | None, str]:
    """Return ``(text_or_none, content_from)`` from downloaded attachment bytes."""
    if not content:
        return None, "empty"
    if content[:5] == b"%PDF-":
        try:
            import pymupdf

            with pymupdf.open(stream=content, filetype="pdf") as doc:
                text = "\f".join(page.get_text() for page in doc)
            text = text.strip()
            if len(text) < 80:
                return None, "pdf_scanned"
            return text, "pdf"
        except Exception:  # noqa: BLE001
            return None, "pdf_failed"
    if content[:4] == b"PK\x03\x04":
        return None, "zip_skipped"
    low_url = (url or "").lower()
    if low_url.endswith((".html", ".htm")) or b"<html" in content[:512].lower():
        if "ixbrl" in low_url and not looks_like_result("html", content):
            return None, "html_blocked"
        try:
            from bs4 import BeautifulSoup

            soup = BeautifulSoup(content, "lxml")
            text = " ".join(soup.get_text(" ", strip=True).split())
            return (text, "html") if text else (None, "html_empty")
        except Exception:  # noqa: BLE001
            return None, "html_failed"
    if low_url.endswith(".xml") or b"xbrl" in content[:2048].lower():
        if not looks_like_result("xml", content):
            return None, "xml_blocked"
        text = content.decode("utf-8", errors="replace").strip()
        return (text, "xml") if text else (None, "xml_empty")
    return None, "unsupported"


def _is_allowed_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in ALLOWED_HOSTS


def fetch_and_extract(
    urls: list[str],
    cache_dir: str | Path,
    *,
    max_items: int = 25,
    min_interval_s: float = 0.55,
    downloader: Callable[[str], bytes | None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, dict]:
    """Download, cache, and extract text for up to `max_items` allowlisted exchange URLs."""
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    results: dict[str, dict] = {}
    unique_urls = [u for u in dict.fromkeys(urls) if _is_allowed_url(u)]

    if downloader is None:
        try:
            from curl_cffi import requests as creq

            sess = creq.Session(impersonate="chrome")
            sess.get("https://www.nseindia.com/", timeout=20)
            hdr = {"Referer": "https://www.nseindia.com/"}
            block_streak = 0

            def _dl(u: str) -> bytes | None:
                nonlocal block_streak
                if block_streak >= 3:
                    return None
                r = sess.get(u, headers=hdr, timeout=25)
                if r.status_code in (401, 403):
                    block_streak += 1
                    return None
                if r.status_code != 200 or len(r.content) > MAX_BYTES:
                    return None
                block_streak = 0
                return r.content

            downloader = _dl
        except Exception:  # noqa: BLE001
            return results

    fetched_now = 0
    for url in unique_urls:
        url_sha = hashlib.sha256(url.encode("utf-8")).hexdigest()
        meta_path = cdir / f"{url_sha}.json"
        if meta_path.exists():
            results[url] = json.loads(meta_path.read_text(encoding="utf-8"))
            continue
        if fetched_now >= max_items:
            continue
        if fetched_now > 0 and min_interval_s > 0:
            sleep_fn(min_interval_s)
        fetched_now += 1
        body = downloader(url)
        if body is None:
            continue
        text, content_from = extract_text_from_bytes(body, url)
        # Keep up to 100k chars in cache to avoid bloating JSONL / test DB rows.
        if text is not None:
            text = text[:100_000]
        rec = {
            "url": url,
            "byte_size": len(body),
            "content_from": content_from,
            "content": text,
            "content_md5": hashlib.md5(text.encode("utf-8")).hexdigest() if text else None,
        }
        meta_path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        results[url] = rec
    return results
