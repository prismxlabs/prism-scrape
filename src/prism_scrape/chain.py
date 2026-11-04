"""Learned provider order for a page fetch, plus the direct client.

Cost breaks ties until a domain has a history. A bot-wall returned as HTTP 200
is a failure, so the next provider is tried and the scoreboard records it.
"""
from __future__ import annotations

import html as html_mod
import json
import os
import re
import time
import urllib.parse
import urllib.request

from prism_scrape.budget import charge
from prism_scrape.ssrf import ScrapeError, assert_public_url
from prism_scrape.state import connect, locked
from prism_scrape.transport import UNLOCKER_API, firecrawl

TIMEOUT = 15
MAX_CHARS = 8000
MAX_BYTES = 8 * 1024 * 1024
CACHE_TTL_S = 24 * 3600
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

_COST_RANK = {"direct": 0, "scraperapi": 1, "scrapingbee": 2,
              "firecrawl": 3, "apify": 3, "brightdata": 4}
RENDERING = ("scraperapi", "scrapingbee", "firecrawl")
_BLOCK_RE = re.compile(
    r"(captcha|are you a robot|access denied|attention required|"
    r"unusual traffic|verify you are human|cloudflare|just a moment|"
    r"enable javascript and cookies|request blocked|error 1020)", re.I)


class Blocked(ScrapeError):
    pass


class _NoInternalRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_NoInternalRedirect)


def http_get(url: str, headers: dict | None = None, timeout: int = TIMEOUT) -> bytes:
    assert_public_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": _UA, **(headers or {})})
    with _OPENER.open(req, timeout=timeout) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ScrapeError(f"Response exceeds {MAX_BYTES} bytes; refusing.")
    return data


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>|</tr>", "\n", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    raw = html_mod.unescape(raw)
    raw = re.sub(r"[ \t]+", " ", raw)
    raw = re.sub(r"\n\s*\n+", "\n", raw)
    return raw.strip()


def looks_blocked(text: str) -> bool:
    if len(text.strip()) < 80:
        return True
    return bool(_BLOCK_RE.search(text[:1500]))


def domain_of(url: str) -> str:
    return urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")


def record_outcome(domain: str, provider: str, ok: bool, latency: float) -> None:
    with locked():
        con = connect()
        try:
            con.execute(
                "INSERT OR IGNORE INTO provider_stats (domain, provider) VALUES (?, ?)",
                (domain, provider))
            column = "successes" if ok else "failures"
            con.execute(
                f"UPDATE provider_stats SET {column} = {column} + 1, "
                "total_latency = total_latency + ?, last_used = ? "
                "WHERE domain = ? AND provider = ?",
                (latency, time.time(), domain, provider))
            con.commit()
        finally:
            con.close()


def _score(successes: int, failures: int) -> float:
    return (successes + 1) / (successes + failures + 2)


def _configured() -> list[tuple]:
    rows = []
    for name, env, fn, is_html in _PROVIDER_SPECS:
        if env is None or os.environ.get(env):
            rows.append((name, env, fn, is_html))
    return rows


def provider_order(domain: str, lane: str = "chat") -> list[tuple]:
    """Configured providers, best historical success first, then cheapest."""
    with locked():
        con = connect()
        try:
            stats = {provider: (ok, bad) for provider, ok, bad in con.execute(
                "SELECT provider, successes, failures FROM provider_stats WHERE domain = ?",
                (domain,))}
        finally:
            con.close()

    def bound(fn):
        return lambda url, _fn=fn: _fn(url, lane=lane)

    ranked = sorted(_configured(), key=lambda row: (
        -_score(*stats.get(row[0], (0, 0))), _COST_RANK.get(row[0], 9)))
    return [(name, env, bound(fn), is_html) for name, env, fn, is_html in ranked]


def active_provider() -> str:
    rows = _configured()
    return rows[0][0] if rows else "direct"


def scraper_report() -> str:
    with locked():
        con = connect()
        try:
            rows = con.execute(
                "SELECT domain, provider, successes, failures, total_latency "
                "FROM provider_stats ORDER BY domain, successes * 1.0 / "
                "(successes + failures + 1) DESC").fetchall()
        finally:
            con.close()
    if not rows:
        return "No scraping history yet — the scoreboard fills in as Tier 3 is used."
    lines, current = [], None
    for dom, prov, ok, bad, latency in rows:
        if dom != current:
            lines.append(f"\n{dom}:")
            current = dom
        n = ok + bad
        avg = latency / n if n else 0
        lines.append(f"  {prov}: {ok}/{n} ok ({_score(ok, bad):.0%} score, avg {avg:.2f}s)")
    return "Learned scraper performance by domain:" + "".join("\n" + line for line in lines)


def _fetch_direct(url: str, *, lane: str) -> str:
    return http_get(url).decode("utf-8", "replace")


def _fetch_scraperapi(url: str, *, lane: str) -> str:
    charge(lane, "scraperapi")
    query = urllib.parse.urlencode({
        "api_key": os.environ["SCRAPERAPI_API_KEY"], "url": url, "render": "true"})
    return http_get(f"https://api.scraperapi.com/?{query}").decode("utf-8", "replace")


def _fetch_scrapingbee(url: str, *, lane: str) -> str:
    charge(lane, "scrapingbee")
    query = urllib.parse.urlencode({
        "api_key": os.environ["SCRAPINGBEE_API_KEY"], "url": url, "render_js": "true"})
    return http_get(f"https://app.scrapingbee.com/api/v1/?{query}").decode("utf-8", "replace")


def _fetch_brightdata(url: str, *, lane: str) -> str:
    charge(lane, "brightdata")
    req = urllib.request.Request(
        UNLOCKER_API,
        data=json.dumps({
            "zone": os.environ.get("BRIGHTDATA_ZONE", "web_unlocker1"),
            "url": url, "format": "raw"}).encode(),
        headers={"Authorization": f"Bearer {os.environ['BRIGHTDATA_API_KEY']}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
        return response.read().decode("utf-8", "replace")


def _fetch_apify(url: str, *, lane: str) -> str:
    charge(lane, "apify")
    endpoint = ("https://api.apify.com/v2/acts/apify~rag-web-browser/"
                f"run-sync-get-dataset-items?token={os.environ['APIFY_API_KEY']}")
    req = urllib.request.Request(
        endpoint,
        data=json.dumps({"query": url, "maxResults": 1, "outputFormats": ["markdown"]}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as response:
        items = json.loads(response.read().decode("utf-8", "replace"))
    if items and isinstance(items, list):
        return items[0].get("markdown") or items[0].get("text") or ""
    raise ScrapeError("Apify returned no items")


def _fetch_firecrawl(url: str, *, lane: str) -> str:
    # The chat cap is smaller than the fetcher cap; the same function enforces whichever lane called.
    return firecrawl(url, timeout=45, lane=lane).text


_PROVIDER_SPECS = [
    ("brightdata", "BRIGHTDATA_API_KEY", _fetch_brightdata, True),
    ("firecrawl", "FIRECRAWL_API_KEY", _fetch_firecrawl, True),
    ("scrapingbee", "SCRAPINGBEE_API_KEY", _fetch_scrapingbee, True),
    ("scraperapi", "SCRAPERAPI_API_KEY", _fetch_scraperapi, True),
    ("apify", "APIFY_API_KEY", _fetch_apify, False),
    ("direct", None, _fetch_direct, True),
]


def _cache_get(table: str, url: str) -> tuple | None:
    column = "text" if table == "pages" else "html"
    with locked():
        con = connect()
        try:
            return con.execute(
                f"SELECT fetched_at, provider, {column} FROM {table} WHERE url=?",
                (url,)).fetchone()
        finally:
            con.close()


def _cache_put(table: str, url: str, provider: str, body: str) -> None:
    column = "text" if table == "pages" else "html"
    with locked():
        con = connect()
        try:
            con.execute(
                f"INSERT OR REPLACE INTO {table} (url, fetched_at, provider, {column}) "
                "VALUES (?, ?, ?, ?)",
                (url, time.time(), provider, body))
            con.commit()
        finally:
            con.close()


def _walk(url: str, *, lane: str, render: bool, html: bool) -> tuple[str, str]:
    assert_public_url(url)
    domain = domain_of(url)
    errors = []
    saw = False
    for name, _env, fn, is_html in provider_order(domain, lane):
        if html and not is_html:
            continue
        if render and name not in RENDERING:
            continue
        saw = True
        started = time.time()
        try:
            raw = fn(url)
            text = html_to_text(raw) if is_html else raw
            if looks_blocked(text):
                raise Blocked("blocked page (login, CAPTCHA or bot wall)")
            record_outcome(domain, name, True, time.time() - started)
            return (raw if html else text), name
        except Exception as exc:  # noqa: BLE001
            record_outcome(domain, name, False, time.time() - started)
            errors.append(f"{name}: {exc}")
    if errors and all("blocked page" in item for item in errors):
        raise Blocked("the site served a login, CAPTCHA or bot wall to every route")
    if not saw:
        raise ScrapeError("no " + ("rendering " if render else "") + "provider is configured")
    arrow = "→" if not html else "->"
    raise ScrapeError(f"All providers failed {arrow} " + " | ".join(errors))


def fetch_text(url: str, *, lane: str = "chat") -> tuple[str, str]:
    """Readable text and the provider name. Cached for 24h. Chat lane unless told otherwise."""
    assert_public_url(url)
    cached = _cache_get("pages", url)
    if cached and time.time() - cached[0] < CACHE_TTL_S:
        return cached[2], f"{cached[1]} (cached)"
    text, name = _walk(url, lane=lane, render=False, html=False)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + f"\n[truncated at {MAX_CHARS} chars]"
    _cache_put("pages", url, name, text)
    return text, name


def fetch_html(url: str, *, render: bool = False, lane: str = "chat") -> tuple[str, str]:
    """Raw HTML and the provider name. A rendering fetch ignores a direct-fetch cache entry."""
    assert_public_url(url)
    cached = _cache_get("html_pages", url)
    if cached and time.time() - cached[0] < CACHE_TTL_S and (not render or cached[1] in RENDERING):
        return cached[2], f"{cached[1]} (cached)"
    raw, name = _walk(url, lane=lane, render=render, html=True)
    _cache_put("html_pages", url, name, raw)
    return raw, name
