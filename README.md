# prism-scrape

Shared fetching for Data_Prism (fetcher lane) and Spectra (chat lane).

- One provider chain: direct, ScraperAPI, ScrapingBee, Firecrawl, Bright Data, Apify.
- One SSRF guard (`assert_public_url`) on every page URL and every direct redirect.
- One per-site scoreboard and 24h page cache, in a single SQLite file.
- Per-day budgets, split by lane. Firecrawl keeps the existing caps as daily limits: `FIRECRAWL_MAX_PER_PROCESS` (fetchers, default 100) and `PRISM_FIRECRAWL_MAX_PER_PROCESS` (chats, default 50). Override any pair with `PRISM_SCRAPE_BUDGET_FETCHER_FIRECRAWL` or `PRISM_SCRAPE_BUDGET_CHAT_SCRAPERAPI`.
- `discover_endpoints(url)` opens the page in headless Playwright and lists the JSON/XHR calls. No login and no CAPTCHA handling. Playwright is optional (`pip install prism-scrape[discover]`); Data_Prism's environment already has it.

Both processes must share one state file or the budgets and the scoreboard diverge:

```bash
export PRISM_SCRAPE_STATE=/var/lib/prism-scrape/state.db
```

The default path is `~/.local/share/prism-scrape/state.db`.

`unlock()` is the raw-byte entry Data_Prism already calls (Bright Data, then Firecrawl when that is safe). `fetch_text()` and `fetch_html()` walk the learned chain for Spectra. Apify's page fetch returns markdown, so it is not used for archived bytes. Keyword posts go through Data_Prism's NEW-31 Apify actor, not a logged-in X session.
