"""Block fetches of internal addresses.

The box has an instance role. An unfiltered fetch of the metadata address would
hand live credentials back as page text, and a redirect can aim at it after a
public URL was allowed. Check the resolved address, not only the scheme.
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.parse


class ScrapeError(RuntimeError):
    pass


def _host_is_public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        # `not is_global` also rejects CGNAT 100.64.0.0/10, which Python does
        # not mark private. The explicit categories stay so the intent is obvious.
        if (not addr.is_global or addr.is_private or addr.is_loopback
                or addr.is_link_local or addr.is_reserved or addr.is_multicast
                or addr.is_unspecified):
            return False
    return True


def assert_public_url(url: str) -> None:
    """Raise unless url is http(s), on port 80/443, and every resolved address is public."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ScrapeError("Only http(s) URLs are allowed.")
    host = parsed.hostname
    if not host:
        raise ScrapeError("URL has no host.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port not in (80, 443):
        raise ScrapeError(f"Refusing non-web port {port} (SSRF guard).")
    if not _host_is_public(host):
        raise ScrapeError("Refusing to fetch a non-public/internal address (SSRF guard).")
