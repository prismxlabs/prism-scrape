# Tracker Forward Capture (NSE Main Board)

End-to-end NSE main-board forward-capture suite for the 13 tracker streams in
`prism_trackers`, verified live against NSE (`2026-12-30..2026-12-31`), the
real 2,669-company universe exported from `prism_trackers.company`, real PDF
and iXBRL attachment extraction (`nsearchives.nseindia.in`), and an idempotent
double-load into cloned `fwd_*` tables on the writable test database
(`data_prism.public` on `3.108.68.19:5434`).

## 1. Verified Live NSE API Contracts

| Feed | Endpoint | Live Verified (31 Dec 2026) | Key Notes |
|---|---|---|---|
| Announcements | `/api/corporate-announcements?index=equities&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY` | `200 OK` list (`871` rows for `30..31 Dec`) | `sm_isin` sometimes holds legacy/pre-split codes (88 rows incl. `ASIANPAINT`, `AXISBANK`, `EDELWEISS`); falls back to `symbol`/name lookup with `isin_resolved_via` recorded. |
| Results (integrated) | `/api/integrated-filing-results?index=equities&type=Integrated%20Filing-%20Financials&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY&page=N&size=200` | `200 OK` paged (`7` rows for `30..31 Dec`, `5` main-board) | Ranked integrated > legacy, consolidated > standalone, original > revision. Universe ISIN resolved by `symbol`. |
| Results (legacy XBRL) | `/api/corporates-financial-results?index=equities&period=Quarterly&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY` | `200 OK` list (`0` rows — filers migrated to integrated) | Content guard rejects HTML/Akamai block pages. |
| SHP (Reg 31) | `/api/corporate-share-holdings-master?index=equities&symbol=<SYM>` | `200 OK` list (`235/235` rows valid for 5 sample symbols) | Summary rows only (`pr_and_prgrp`, `public_val`, `employeeTrusts`); sum checked within `0.35` pp of `100`. |
| PIT (IT-PIT-Annual) | `/api/corporate-IT-PIT-Annual?index=equities&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY` | `200 OK` list (`1,057` main-board components) | Trade-date window (`lookback_days`), no `symbol` field (resolved by `companyName`). `event_key` excludes re-stamped `brodcastDt`. |
| PIT-GG (May 2026+) | `/api/corporates-pit-gg?index=equities&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY` | `200 OK` (`79` rows for `30..31 Dec`) | Company-filed XBRL filing index (`appId`, `xmlFileName`, `ixbrl`). |
| SAST (Reg 29) | `/api/corporate-sast-reg29?index=equities&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY` | `200 OK` (`3` rows) | Uses NSE's `attachement` key spelling; retries verbatim paging glitches. |
| Pledges (Reg 31/32 events) | `/api/corporate-pledgedata-sast3132?index=equities&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY` | `200 OK` (`9` rows) | All percentages bounded `[0, 100]`; retries verbatim paging glitches. |
| Pledges (level snapshot) | `/api/corporate-pledgedata?index=equities&symbol=<SYM>` | `200 OK` (`5/5` sample symbols) | Captures `percPromoterShares`, `percSharesPledged`, and `percPromoterHolding`. |
| Attachments | `nsearchives.nseindia.in` / `.com` | `15/15` extracted (`13` PDF avg `5,445` chars, `2` iXBRL HTML avg `19,535` chars) | Allowlisted exchange hosts only; cached by URL SHA-256; computes `content_md5`. |

## 2. `prism_trackers` Schema & Snapshot Cutoff

Inspected read-only on `3.108.68.19:5434` (`prism_trackers`, 32 tables; role
`srikanth` is read-only on `prism_trackers` and writable on `data_prism.public`):

- `company`: `7,856` rows — **`2,669` current `NSE main board` + `448` old-ISIN rows**, `592` `NSE SME`, `511` `BSE only`, `3,636` `Not on the NSE list`.
- Snapshot boundary: almost all tracker tables stop at `2026-12-30` (except `6` NSDL bond rows on `2026-12-31` and future-dated scheduled events in `tracker_event` / `corporate_action`). Running the initial capture with `--since 2026-12-30 --cursor-inclusive` ensures zero missed `2026-12-31` NSE filings, while `ON CONFLICT DO NOTHING` deduplicates any overlap.
- Every tracker table enforces both `tracker_id UNIQUE` and `fact_key UNIQUE` (32-char lowercase hex MD5). `filing` enforces `url UNIQUE`; `record_filing` enforces `(tracker, tracker_id, filing_id) PK`.

## 3. Modules

- `src/prism_scrape/nse_universe.py`: `MainBoardUniverse`, `EQUITY_L.csv` parser (`EQ`/`BE`/`BZ`), ISO 6166 check digit, completeness guard, old-ISIN alias folding, collision refusal, tri-state lookup.
- `src/prism_scrape/nse_classify.py`: Deterministic 13-tracker classifier (`trackers-clf-1.0`) with `newspaper` veto, `\bpresentation` boundary, ESG veto, multi-tag routing.
- `src/prism_scrape/nse_forward.py`: Chunked announcements capture with `--cursor-inclusive`, legacy `sm_isin` fallback via symbol/name, bare-filename archive URL expansion, unknown-ISIN quarantine, reusable cookie-warmed session factory.
- `src/prism_scrape/nse_feeds.py`: Structured adapters for `results`, `shp`, `itpit`, `pitgg`, `sast`, `pledge_events`, and `pledge_snapshots` (including `promoter_holding_pct`).
- `src/prism_scrape/nse_attachments.py`: Polite allowlisted attachment fetcher (`.in` and `.com` exchange archives), PyMuPDF/HTML/XML text extraction, URL-hash cache, high-confidence parsers (`extract_amount_cr`, `extract_delivery_months`, `extract_credit_rating` with ESG veto).
- `src/prism_scrape/prism_trackers_schema.py`: Exact 1:1 `prism_trackers` DDL + idempotent loader (`ON CONFLICT DO NOTHING`, NULL-safe `filing.content` backfill).
- `src/prism_scrape/trackers_loader.py`: Generic `LoaderSchema` SQL builder and offline `validate_output_dir()`.
- `src/prism_scrape/trackers_cli.py`: Single CLI supporting `--fixture-dir`, `--validate-only`, `--extract-attachments N`, and `--load-pg-prefix PREFIX`.

## 4. End-to-End Live Test Results (31 Dec 2026)

- **Captured & validated:** `2,253` unique records across all 8 feeds and 13 trackers (`0` cross-file duplicates, `0` errors, `0` unknown announcements; `88/88` legacy `sm_isin` announcements recovered).
  - By feed: `announcements: 860`, `itpit: 1057`, `pitgg: 79`, `pledge_events: 9`, `pledge_snapshots: 5`, `results: 5`, `sast: 3`, `shp: 235`.
  - By tracker: `approvals: 5`, `capex: 8`, `fundraises: 19`, `governance: 96`, `government_contracts: 1`, `guidance: 27`, `legal: 23`, `ma: 41`, `orders: 20`, `ownership: 1393`, `pledges: 223`, `ratings: 24`, `results: 13`.
- **Attachments extracted:** `15/15` (`13` PDFs, `2` iXBRL HTML).
- **Test DB load (`data_prism.public.fwd_*` on `3.108.68.19:5434`):**
  - Run 1 inserted: `order_win: 20`, `government_contract: 1`, `credit_rating: 24`, `fundraise: 19`, `approval: 5`, `capex_project: 8`, `management_change: 96`, `legal_event: 23`, `quarterly_result: 3`, `insider_trade: 1057`, `pledge_event: 9`, `pledge_quarter: 5`, `tracker_event: 99`, `record_filing: 307` (`0` orphan links).
  - Run 2 (idempotency): **`0` rows inserted across every single table.**
  - Sample parsed PDF fields landed in DB: `order_win` (`67.42 Cr / 60m`, `674.0 Cr`, `148.17 Cr`, `200.0 Cr`, `206.7 Cr`), `credit_rating` (`Infomerics BBB Stable`, `CRISIL AA- Stable Upgrade 805.0 Cr`, `CARE A- Stable Reaffirm 100.0 Cr`), `legal_event` (`0.82 Cr`).

## 5. Remaining Operational Steps (Lead-side / Approval-gated)

1. **Direct write access to `prism_trackers`:** Role `srikanth` is read-only on `prism_trackers`, so live verification ran against cloned `data_prism.public.fwd_*` tables on `3.108.68.19:5434`. Once write role (or promotion script on `/home/ubuntu/prism-trackers`) is granted, run with `--load-pg-prefix ""` against `prism_trackers`.
2. **Full 2,669-symbol SHP & pledge snapshot sweep + nightly cron:** Per-symbol sweeps ran on 5 sample symbols (`RELIANCE`, `TCS`, `HDFCBANK`, `COFORGE`, `BEL`) to avoid blasting NSE during verification; run the full sweep weekly/nightly once scheduled.
3. **Commit & push to GitHub:** Per the note that the test server DB resets periodically, confirm when ready to commit and push branch `auto/da81ba1dba8822bfbf5a` to `origin`.
