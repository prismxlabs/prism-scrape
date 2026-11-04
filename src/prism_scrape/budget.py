"""Per-day spend, split between fetcher jobs and chat fetches.

A per-process counter let each process empty the shared account on its own.
The ledger is the state file, so a fetcher and a chat draw from separate
daily caps of the same providers.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from prism_scrape.state import connect, locked

# Paid providers only. direct is free and is not charged.
_DEFAULTS = {
    ("fetcher", "firecrawl"): 100,
    ("chat", "firecrawl"): 50,
    ("fetcher", "brightdata"): 200,
    ("chat", "brightdata"): 40,
    ("fetcher", "scraperapi"): 100,
    ("chat", "scraperapi"): 40,
    ("fetcher", "scrapingbee"): 100,
    ("chat", "scrapingbee"): 40,
    ("fetcher", "apify"): 50,
    ("chat", "apify"): 20,
}


class BudgetExceeded(RuntimeError):
    pass


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def cap_for(lane: str, provider: str) -> int:
    """Daily cap. PRISM_SCRAPE_BUDGET_<LANE>_<PROVIDER> wins.

    Firecrawl still honours the two caps already set on the box, read as the
    daily limit for that lane rather than a counter that resets every process.
    """
    named = os.environ.get(f"PRISM_SCRAPE_BUDGET_{lane.upper()}_{provider.upper()}")
    if named:
        return int(named)
    if provider == "firecrawl" and lane == "fetcher":
        return int(os.environ.get("FIRECRAWL_MAX_PER_PROCESS", "100"))
    if provider == "firecrawl" and lane == "chat":
        return int(os.environ.get("PRISM_FIRECRAWL_MAX_PER_PROCESS", "50"))
    try:
        return _DEFAULTS[(lane, provider)]
    except KeyError:
        raise RuntimeError(f"no daily budget for {lane}/{provider}") from None


def spent(lane: str, provider: str, day: str | None = None) -> int:
    day = day or _today()
    with locked():
        con = connect()
        try:
            row = con.execute(
                "SELECT used FROM spend WHERE day=? AND lane=? AND provider=?",
                (day, lane, provider)).fetchone()
            return int(row[0]) if row else 0
        finally:
            con.close()


def charge(lane: str, provider: str) -> None:
    """Count one paid attempt. Refusals that happen before this call spend nothing."""
    if provider == "direct":
        return
    cap = cap_for(lane, provider)
    day = _today()
    with locked():
        con = connect()
        try:
            row = con.execute(
                "SELECT used FROM spend WHERE day=? AND lane=? AND provider=?",
                (day, lane, provider)).fetchone()
            used = int(row[0]) if row else 0
            if used >= cap:
                raise BudgetExceeded(
                    f"{provider} {lane} daily budget of {cap} requests used up")
            con.execute(
                """INSERT INTO spend (day, lane, provider, used) VALUES (?, ?, ?, 1)
                   ON CONFLICT (day, lane, provider) DO UPDATE SET used = used + 1""",
                (day, lane, provider))
            con.commit()
        finally:
            con.close()
