"""Polite GET: one session shape, bounded retry, query strings scrubbed from logs.

Host-specific CA bundles stay with the caller. This module only applies the
bundle the caller names, and it never turns verification off by itself.
"""
from __future__ import annotations

import logging
import re
import time

import requests

log = logging.getLogger(__name__)
_SCRUB = re.compile(r"\?[^\s'\"]+")


def scrub(text: str) -> str:
    return _SCRUB.sub("?<query-scrubbed>", text)


def make_session(user_agent: str, extra_headers: dict | None = None,
                 impersonate: str | None = None, verify: bool = True):
    """Plain requests, or curl_cffi when impersonate is set (a browser TLS fingerprint)."""
    if impersonate:
        from curl_cffi import requests as creq
        session = creq.Session(impersonate=impersonate, verify=verify)
        if extra_headers:
            session.headers.update(extra_headers)
        return session
    session = requests.Session()
    session.verify = verify
    session.headers.update({"User-Agent": user_agent, "Accept": "*/*"})
    if extra_headers:
        session.headers.update(extra_headers)
    return session


def get(session, url: str, *, params: dict | None = None, timeout: int = 30,
        retries: int = 3, backoff: float = 2.0, allow_redirects: bool = True,
        ca_for=None, sleep=time.sleep):
    """GET with bounded backoff. A deterministic 4xx is raised at once; 408 and 429 are retried.

    ca_for(url) returns a CA bundle path or True. A session created with verify=False
    keeps that choice. allow_redirects=False returns a 3xx for the caller to inspect.
    """
    last_exc: Exception | None = None
    ca = ca_for(url) if ca_for is not None else True
    kw = {"verify": ca} if ca is not True and getattr(session, "verify", True) is True else {}
    if not allow_redirects:
        kw["allow_redirects"] = False
    for attempt in range(1, retries + 1):
        try:
            response = session.get(url, params=params, timeout=timeout, **kw)
            response.raise_for_status()
            return response
        except Exception as exc:  # noqa: BLE001
            reported = getattr(exc, "response", None)
            code = getattr(reported, "status_code", None)
            if code is not None and 400 <= code < 500 and code not in (408, 429):
                raise
            last_exc = exc
            log.warning("GET %s failed (attempt %d/%d): %s",
                        scrub(url), attempt, retries, scrub(str(exc)))
            if attempt < retries:
                wait = backoff ** attempt
                if code == 429:
                    retry_after = None
                    if reported is not None:
                        retry_after = getattr(reported, "headers", {}).get("Retry-After")
                    try:
                        wait = max(wait, float(retry_after)) if retry_after else max(wait, 30.0)
                    except (TypeError, ValueError):
                        wait = max(wait, 30.0)
                    wait = min(wait, 120.0)
                sleep(wait)
    assert last_exc is not None
    raise last_exc
