"""Shared scraping toolkit for Data_Prism fetchers and Spectra chats."""

from prism_scrape.budget import BudgetExceeded, cap_for, charge, spent
from prism_scrape.chain import (
    Blocked,
    RENDERING,
    active_provider,
    domain_of,
    fetch_html,
    fetch_text,
    html_to_text,
    http_get,
    looks_blocked,
    provider_order,
    record_outcome,
    scraper_report,
)
from prism_scrape.discover import discover_endpoints
from prism_scrape.ssrf import ScrapeError, assert_public_url
from prism_scrape.state import state_path
from prism_scrape.transport import FIRECRAWL_API, UNLOCKER_API, firecrawl, unlock

__all__ = [
    "Blocked",
    "BudgetExceeded",
    "FIRECRAWL_API",
    "RENDERING",
    "ScrapeError",
    "UNLOCKER_API",
    "active_provider",
    "assert_public_url",
    "cap_for",
    "charge",
    "discover_endpoints",
    "domain_of",
    "fetch_html",
    "fetch_text",
    "firecrawl",
    "html_to_text",
    "http_get",
    "looks_blocked",
    "provider_order",
    "record_outcome",
    "scraper_report",
    "spent",
    "state_path",
    "unlock",
]
