"""Raw-byte transports shared by Data_Prism's unlock() and the page chain.

unlock() stays Bright Data, then Firecrawl, because callers that archive a
document need the publisher's bytes. Firecrawl re-renders and re-encodes, so
it is refused for binary URLs and for any call that must not follow redirects.
"""
from __future__ import annotations

import logging
import os
import re
from urllib.parse import urlsplit

import requests

from prism_scrape.budget import charge
from prism_scrape.ssrf import assert_public_url

log = logging.getLogger(__name__)

UNLOCKER_API = "https://api.brightdata.com/request"
FIRECRAWL_API = "https://api.firecrawl.dev/v1/scrape"
_BINARY_EXT = re.compile(
    r"\.(pdf|xlsx?|xlsm|docx?|pptx?|zip|gz|7z|rar|csv\.gz|png|jpe?g|gif)$", re.I)
_TEXT_TYPE = re.compile(
    r"^(text/|application/(json|xml|javascript|xhtml\+xml|[\w.-]+\+(json|xml)))", re.I)
_scrub_re = re.compile(r"\?[^\s'\"]+")


def _scrub(text: str) -> str:
    return _scrub_re.sub("?<query-scrubbed>", text)


def _brightdata(url: str, *, timeout: int, country: str | None, token: str | None,
                zone: str | None, allow_redirects: bool, lane: str) -> requests.Response:
    token = token or os.environ.get("BRIGHTDATA_API_KEY")
    zone = zone or os.environ.get("BRIGHTDATA_ZONE", "web_unlocker1")
    if not token:
        raise RuntimeError(
            "BRIGHTDATA_API_KEY not set in environment — required for the unlocker transport")
    charge(lane, "brightdata")
    payload = {"zone": zone, "url": url, "format": "raw"}
    if country:
        payload["country"] = country
    log.info("unlocker: fetching %s via Bright Data zone %s", _scrub(url), zone)
    response = requests.post(
        UNLOCKER_API, headers={"Authorization": f"Bearer {token}"},
        json=payload, timeout=timeout, allow_redirects=allow_redirects)
    if not (300 <= response.status_code < 400 and not allow_redirects):
        response.raise_for_status()
    return response


def firecrawl(url: str, *, timeout: int = 90, country: str | None = None,
              token: str | None = None, lane: str = "fetcher") -> requests.Response:
    """Fetch a text page through Firecrawl. Returns a Response with the site's status and body."""
    token = token or os.environ.get("FIRECRAWL_API_KEY")
    if not token:
        raise RuntimeError("FIRECRAWL_API_KEY not set in environment")
    if _BINARY_EXT.search(urlsplit(url).path):
        raise RuntimeError("Firecrawl returns parsed text, not file bytes; refusing a binary URL")
    charge(lane, "firecrawl")
    payload = {"url": url, "formats": ["rawHtml"], "timeout": timeout * 1000}
    if country:
        payload["location"] = {"country": country.upper()}
    log.info("firecrawl: fetching %s", _scrub(url))
    api = requests.post(
        FIRECRAWL_API, headers={"Authorization": f"Bearer {token}"},
        json=payload, timeout=timeout + 30)
    api.raise_for_status()
    body = api.json()
    if not body.get("success"):
        raise RuntimeError(f"Firecrawl: {str(body.get('error'))[:200]}")
    data = body.get("data") or {}
    meta = data.get("metadata") or {}
    ctype = meta.get("contentType") or ""
    if ctype and not _TEXT_TYPE.match(ctype):
        raise RuntimeError(f"Firecrawl returns parsed text, not file bytes; got {ctype}")
    response = requests.Response()
    response.status_code = int(meta.get("statusCode") or 200)
    response._content = (data.get("rawHtml") or "").encode("utf-8")
    response.encoding = "utf-8"
    response.headers["Content-Type"] = (ctype.split(";")[0] if ctype else "text/html") + "; charset=utf-8"
    response.url = meta.get("url") or meta.get("sourceURL") or url
    response.reason = "Firecrawl"
    response.raise_for_status()
    return response


def unlock(url: str, *, timeout: int = 90, country: str | None = None,
           token: str | None = None, zone: str | None = None,
           allow_redirects: bool = True, fallback: bool = True,
           lane: str = "fetcher") -> requests.Response:
    """Bright Data Web Unlocker, then Firecrawl when that cannot change the bytes we store.

    Redirect-guarded calls and fallback=False never try Firecrawl: it follows
    redirects itself and returns a re-rendered document, not the publisher's file.
    A 404 or 410 from the site is not tried again. If the fallback fails, the
    original Bright Data error is what the caller sees.
    """
    assert_public_url(url)
    try:
        return _brightdata(url, timeout=timeout, country=country, token=token, zone=zone,
                           allow_redirects=allow_redirects, lane=lane)
    except Exception as exc:  # noqa: BLE001
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if (not (allow_redirects and fallback) or code in (404, 410)
                or not os.environ.get("FIRECRAWL_API_KEY")):
            raise
        try:
            return firecrawl(url, timeout=timeout, country=country, lane=lane)
        except Exception as fexc:  # noqa: BLE001
            log.warning("unlocker: Firecrawl fallback for %s failed: %s",
                        _scrub(url), _scrub(str(fexc)))
            raise exc from None
