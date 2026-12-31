"""Exact `prism_trackers` schema binding and idempotent Postgres loader.

Matches the live `prism_trackers` schema inspected on 2026-12-31 (`company`,
`filing`, `record_filing`, `order_win`, `government_contract`,
`quarterly_result`, `insider_trade`, `pledge_event`, `pledge_quarter`,
`credit_rating`, `fundraise`, `approval`, `capex_project`, `management_change`,
`legal_event`, `tracker_event`).

Every table uses `tracker_id UNIQUE` and `fact_key UNIQUE` (32-char hex MD5)
so `INSERT ... ON CONFLICT DO NOTHING` guarantees zero duplicate rows across
re-runs.

Safety: `table_prefix` defaults to `""`, and callers targeting the writable
test database (`data_prism.public` on `3.108.68.19:5434`) pass a strict prefix
such as `"fwd_"` so staging tables never collide with existing schemas.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from prism_scrape.nse_attachments import (
    extract_amount_cr,
    extract_credit_rating,
    extract_delivery_months,
)

_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]*_$|^$")


def md5_fact_key(*parts: object) -> str:
    blob = "|".join("" if p is None else str(p).strip() for p in parts)
    return hashlib.md5(blob.encode("utf-8")).hexdigest()


def _iso_date(raw: str | None) -> dt.date | None:
    if not raw:
        return None
    s = str(raw).strip()
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _tbl(prefix: str, name: str) -> str:
    if not _PREFIX_RE.match(prefix):
        raise ValueError(f"Unsafe table prefix: {prefix!r}")
    return f"{prefix}{name}"


def ddl_statements(prefix: str = "") -> list[str]:
    """Return CREATE TABLE IF NOT EXISTS DDL mirroring `prism_trackers`."""
    t = lambda name: _tbl(prefix, name)  # noqa: E731
    return [
        f"""CREATE TABLE IF NOT EXISTS {t('company')} (
            isin text PRIMARY KEY,
            symbol text,
            name text NOT NULL,
            board text NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now(),
            current_isin text,
            sector text,
            size text
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('filing')} (
            filing_id bigserial PRIMARY KEY,
            url text NOT NULL UNIQUE,
            isin text,
            company text,
            filed_on date,
            title text,
            content text,
            content_from text,
            content_md5 text,
            source_document bigint,
            added_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('record_filing')} (
            tracker text NOT NULL,
            tracker_id text NOT NULL,
            filing_id bigint NOT NULL,
            PRIMARY KEY (tracker, tracker_id, filing_id)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('order_win')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            announced_on date,
            customer text,
            customer_group text,
            customer_type text,
            customer_withheld boolean,
            supplied text,
            value_cr numeric,
            value_low_cr numeric,
            value_high_cr numeric,
            tax text,
            delivery_months numeric,
            delivery_by date,
            stage text,
            domestic_or_export text,
            themes jsonb,
            cancelled_on date,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('government_contract')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            awarded_on date,
            register text,
            buyer text,
            buyer_type text,
            project text,
            winner_as_published text,
            won_by_subsidiary text,
            value_cr numeric,
            annual_charge_cr numeric,
            incentive_cr numeric,
            tariff text,
            bids numeric,
            completion_on date,
            award_type text,
            tender_ref text,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('quarterly_result')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            quarter_end date,
            basis text,
            filed_on date,
            revenue_cr numeric,
            ebitda_cr numeric,
            net_profit_cr numeric,
            net_interest_income_cr numeric,
            operating_margin_pct numeric,
            net_margin_pct numeric,
            exceptional_items_cr numeric,
            lender_or_insurer boolean,
            audit_opinion text,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('insider_trade')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            traded_on date,
            disclosed_on date,
            person text,
            category text,
            side text,
            mode text,
            shares numeric,
            value_cr numeric,
            holding_before_pct numeric,
            holding_after_pct numeric,
            exchange text,
            open_market boolean,
            matched_by_opposite_trade boolean,
            unconfirmed boolean,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('pledge_event')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            event_on date,
            reported_on date,
            promoter text,
            lender text,
            lender_as_filed text,
            event text,
            kind text,
            shares numeric,
            event_pct numeric,
            pledged_before_pct numeric,
            pledged_after_pct numeric,
            promoter_holding_pct numeric,
            check_result text,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('pledge_quarter')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            quarter_end date,
            pledged_pct_of_promoter_holding numeric,
            pledged_pct_of_company numeric,
            promoter_holding_pct numeric,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('credit_rating')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            rated_on date,
            agency text,
            instrument text,
            term text,
            rating text,
            grade text,
            grade_before text,
            notches numeric,
            outlook text,
            outlook_before text,
            watch text,
            action text,
            amount_cr numeric,
            rated_subsidiary text,
            issuer_not_cooperating boolean,
            credit_enhanced boolean,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('fundraise')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            raised_on date,
            type text,
            amount_cr numeric,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('approval')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            event_on date,
            source text,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('capex_project')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            announced_on date,
            source text,
            project text,
            capex_cr numeric,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('management_change')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            announced_on date,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('legal_event')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            event_on date,
            about text,
            amount_cr numeric,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {t('tracker_event')} (
            record_id bigserial PRIMARY KEY,
            tracker_id text NOT NULL UNIQUE,
            fact_key text NOT NULL UNIQUE,
            isin text,
            company text,
            tracker text,
            event_on date,
            headline text,
            direction text,
            details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            worked_out jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            updated_at timestamptz NOT NULL DEFAULT now()
        )""",
    ]


def _insert(cur, table: str, data: dict) -> int:
    cols = list(data.keys())
    vals = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in data.values()]
    col_sql = ", ".join(cols)
    ph = ", ".join(["%s"] * len(cols))
    cur.execute(
        f"INSERT INTO {table} ({col_sql}) VALUES ({ph}) ON CONFLICT DO NOTHING",
        vals,
    )
    return cur.rowcount


def _upsert_filing(cur, prefix: str, *, url: str | None, isin: str, company: str | None,
                   filed_on: dt.date | None, title: str | None, attach_info: dict | None) -> int | None:
    if not url:
        return None
    ft = _tbl(prefix, "filing")
    content = attach_info.get("content") if attach_info else None
    content_from = attach_info.get("content_from") if attach_info else None
    content_md5 = attach_info.get("content_md5") if attach_info else None
    cur.execute(
        f"""INSERT INTO {ft} (url, isin, company, filed_on, title, content, content_from, content_md5)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (url) DO UPDATE SET
                content = COALESCE({ft}.content, EXCLUDED.content),
                content_from = COALESCE({ft}.content_from, EXCLUDED.content_from),
                content_md5 = COALESCE({ft}.content_md5, EXCLUDED.content_md5)
            WHERE {ft}.content IS NULL AND EXCLUDED.content IS NOT NULL
            RETURNING filing_id""",
        (url, isin, company, filed_on, (title or "")[:500] or None, content, content_from, content_md5),
    )
    row = cur.fetchone()
    if row:
        return row[0]
    cur.execute(f"SELECT filing_id FROM {ft} WHERE url=%s", (url,))
    found = cur.fetchone()
    return found[0] if found else None


def _link_filing(cur, prefix: str, tracker: str, tracker_id: str, filing_id: int | None) -> int:
    if filing_id is None:
        return 0
    rt = _tbl(prefix, "record_filing")
    cur.execute(
        f"INSERT INTO {rt} (tracker, tracker_id, filing_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
        (tracker, tracker_id, filing_id),
    )
    return cur.rowcount


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_jsonl_dir_to_pg(
    conn,
    out_dir: str | Path,
    *,
    prefix: str = "",
    create_tables: bool = False,
    attachments: dict[str, dict] | None = None,
) -> dict[str, int]:
    """Load forward-capture JSONL files into `prism_trackers`-shaped tables idempotently."""
    root = Path(out_dir)
    att = attachments or {}
    inserted: Counter = Counter()

    with conn.cursor() as cur:
        if create_tables:
            for stmt in ddl_statements(prefix):
                cur.execute(stmt)

        # 1) Announcements -> tracker tables + filing + record_filing
        for rec in _read_jsonl(root / "nse_announcements.jsonl"):
            isin = rec["isin"]
            comp = rec.get("company")
            fid = str(rec.get("filing_id") or rec["key"])
            filed_on = _iso_date(rec.get("filed_at"))
            url = rec.get("attachment_url")
            ainfo = att.get(url) if url else None
            full_text = "\n".join(
                p for p in (rec.get("category"), rec.get("summary"), ainfo.get("content") if ainfo else None) if p
            )
            filing_pk = _upsert_filing(
                cur, prefix, url=url, isin=isin, company=comp,
                filed_on=filed_on, title=rec.get("summary") or rec.get("category"), attach_info=ainfo,
            )
            if filing_pk is not None and url:
                inserted["filing_seen"] += 1

            trackers = rec.get("trackers") or []
            det_base = {
                "source": rec.get("source"),
                "filed_isin": rec.get("filed_isin"),
                "category": rec.get("category"),
                "doc_type": rec.get("doc_type"),
                "attachment_url": url,
            }
            for tr in trackers:
                if tr == "orders":
                    tid = f"nse-{fid}"
                    amt = extract_amount_cr(full_text)
                    dm = extract_delivery_months(full_text)
                    n = _insert(cur, _tbl(prefix, "order_win"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("order_win", isin, fid),
                        "isin": isin, "company": comp, "announced_on": filed_on,
                        "supplied": (rec.get("summary") or "")[:300] or None,
                        "value_cr": amt, "delivery_months": dm, "stage": "Order",
                        "details": det_base,
                    })
                    inserted["order_win"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "order_win", tid, filing_pk)
                elif tr == "government_contracts":
                    tid = f"nse-gov-{fid}"
                    n = _insert(cur, _tbl(prefix, "government_contract"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("government_contract", isin, fid),
                        "isin": isin, "company": comp, "awarded_on": filed_on,
                        "register": "NSE announcement",
                        "project": (rec.get("summary") or "")[:300] or None,
                        "value_cr": extract_amount_cr(full_text),
                        "details": det_base,
                    })
                    inserted["government_contract"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "government_contract", tid, filing_pk)
                elif tr == "ratings":
                    tid = f"nse-cr-{fid}"
                    cr = extract_credit_rating(full_text)
                    n = _insert(cur, _tbl(prefix, "credit_rating"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("credit_rating", isin, fid),
                        "isin": isin, "company": comp, "rated_on": filed_on,
                        "agency": cr.get("agency"), "rating": cr.get("rating"),
                        "grade": cr.get("grade"), "outlook": cr.get("outlook"),
                        "action": cr.get("action"),
                        "amount_cr": extract_amount_cr(full_text),
                        "details": det_base | cr,
                    })
                    inserted["credit_rating"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "credit_rating", tid, filing_pk)
                elif tr == "fundraises":
                    tid = f"nse-fr-{fid}"
                    n = _insert(cur, _tbl(prefix, "fundraise"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("fundraise", isin, fid),
                        "isin": isin, "company": comp, "raised_on": filed_on,
                        "type": rec.get("category") or None,
                        "amount_cr": extract_amount_cr(full_text),
                        "details": det_base,
                    })
                    inserted["fundraise"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "fundraise", tid, filing_pk)
                elif tr == "approvals":
                    tid = f"nse-ap-{fid}"
                    n = _insert(cur, _tbl(prefix, "approval"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("approval", isin, fid),
                        "isin": isin, "company": comp, "event_on": filed_on,
                        "source": "NSE announcement",
                        "details": det_base,
                    })
                    inserted["approval"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "approval", tid, filing_pk)
                elif tr == "capex":
                    tid = f"nse-cx-{fid}"
                    n = _insert(cur, _tbl(prefix, "capex_project"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("capex_project", isin, fid),
                        "isin": isin, "company": comp, "announced_on": filed_on,
                        "source": "NSE announcement",
                        "project": (rec.get("summary") or "")[:300] or None,
                        "capex_cr": extract_amount_cr(full_text),
                        "details": det_base,
                    })
                    inserted["capex_project"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "capex_project", tid, filing_pk)
                elif tr == "governance":
                    tid = f"nse-mc-{fid}"
                    n = _insert(cur, _tbl(prefix, "management_change"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("management_change", isin, fid),
                        "isin": isin, "company": comp, "announced_on": filed_on,
                        "details": det_base,
                    })
                    inserted["management_change"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "management_change", tid, filing_pk)
                elif tr == "legal":
                    tid = f"nse-lg-{fid}"
                    n = _insert(cur, _tbl(prefix, "legal_event"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("legal_event", isin, fid),
                        "isin": isin, "company": comp, "event_on": filed_on,
                        "about": (rec.get("summary") or "")[:300] or None,
                        "amount_cr": extract_amount_cr(full_text),
                        "details": det_base,
                    })
                    inserted["legal_event"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "legal_event", tid, filing_pk)
                else:
                    tid = f"{tr}|nse-{fid}"
                    n = _insert(cur, _tbl(prefix, "tracker_event"), {
                        "tracker_id": tid,
                        "fact_key": md5_fact_key("tracker_event", tr, isin, fid),
                        "isin": isin, "company": comp, "tracker": tr,
                        "event_on": filed_on,
                        "headline": (rec.get("summary") or rec.get("category") or "")[:300] or None,
                        "details": det_base,
                    })
                    inserted["tracker_event"] += n
                    inserted["record_filing"] += _link_filing(cur, prefix, "tracker_event", tid, filing_pk)

        # 2) Quarterly results (best candidate per quarter OR all keyed uniquely)
        for rec in _read_jsonl(root / "nse_results.jsonl"):
            if not rec.get("is_best_for_quarter", True):
                continue
            isin = rec["isin"]
            bcode = "c" if rec.get("basis") == "consolidated" else "s"
            tid = f"{isin}|{rec['period_end']}|{bcode}"
            url = rec.get("pdf_url") or rec.get("primary_url")
            filing_pk = _upsert_filing(
                cur, prefix, url=url, isin=isin, company=rec.get("symbol"),
                filed_on=_iso_date(rec.get("filed_at")),
                title=f"Financial results {rec.get('fiscal_period') or rec['period_end']} ({rec.get('basis')})",
                attach_info=att.get(url) if url else None,
            )
            n = _insert(cur, _tbl(prefix, "quarterly_result"), {
                "tracker_id": tid,
                "fact_key": md5_fact_key("quarterly_result", isin, rec["period_end"], rec.get("basis")),
                "isin": isin, "company": rec.get("symbol"),
                "quarter_end": _iso_date(rec.get("period_end")),
                "basis": (rec.get("basis") or "").capitalize() or None,
                "filed_on": _iso_date(rec.get("filed_at")),
                "details": {"surface": rec.get("surface"), "ixbrl": rec.get("primary_url"), "pdf_url": rec.get("pdf_url")},
            })
            inserted["quarterly_result"] += n
            inserted["record_filing"] += _link_filing(cur, prefix, "quarterly_result", tid, filing_pk)

        # 3) Insider trades (IT-PIT)
        for rec in _read_jsonl(root / "nse_itpit.jsonl"):
            isin = rec["isin"]
            ekey = rec.get("event_key") or rec["key"]
            tid = f"itpit-{ekey[:12]}"
            val_inr = rec.get("value_inr")
            val_cr = round(float(val_inr) / 1e7, 6) if val_inr is not None else None
            n = _insert(cur, _tbl(prefix, "insider_trade"), {
                "tracker_id": tid,
                "fact_key": md5_fact_key("insider_trade", ekey),
                "isin": isin, "company": rec.get("company") or rec.get("symbol"),
                "traded_on": _iso_date(rec.get("txn_to")),
                "disclosed_on": _iso_date(rec.get("broadcast_at") or rec.get("filed_at")),
                "person": rec.get("person_name"),
                "category": rec.get("person_category"),
                "side": (rec.get("txn_type") or "").capitalize() or None,
                "shares": rec.get("quantity"),
                "value_cr": val_cr,
                "exchange": "NSE",
                "details": {"day_holding_shares": rec.get("day_holding_shares"), "source": rec.get("source")},
            })
            inserted["insider_trade"] += n

        # 4) Pledge events (SAST Reg 31/32)
        for rec in _read_jsonl(root / "nse_pledge_events.jsonl"):
            isin = rec["isin"]
            tid = f"nse-plg-{rec.get('seq_id') or rec['key'].split(':', 1)[-1][:12]}"
            url = rec.get("attachment_url")
            filing_pk = _upsert_filing(
                cur, prefix, url=url, isin=isin, company=rec.get("company"),
                filed_on=_iso_date(rec.get("filed_at")),
                title=f"SAST Reg 31 {rec.get('event_type') or 'pledge'}",
                attach_info=att.get(url) if url else None,
            )
            n = _insert(cur, _tbl(prefix, "pledge_event"), {
                "tracker_id": tid,
                "fact_key": md5_fact_key("pledge_event", rec["key"]),
                "isin": isin, "company": rec.get("company") or rec.get("symbol"),
                "event_on": _iso_date(rec.get("event_to")),
                "reported_on": _iso_date(rec.get("reported_on")),
                "promoter": rec.get("promoter_name"),
                "lender_as_filed": rec.get("counterparty"),
                "event": rec.get("event_type"),
                "kind": rec.get("encumbrance_kind"),
                "shares": rec.get("event_shares"),
                "event_pct": rec.get("event_pct"),
                "pledged_before_pct": rec.get("encumbered_pre_pct"),
                "pledged_after_pct": rec.get("encumbered_post_pct"),
                "promoter_holding_pct": rec.get("promoter_holding_pct"),
                "details": {"source": rec.get("source")},
            })
            inserted["pledge_event"] += n
            inserted["record_filing"] += _link_filing(cur, prefix, "pledge_event", tid, filing_pk)

        # 5) Pledge quarterly level snapshots
        for rec in _read_jsonl(root / "nse_pledge_snapshots.jsonl"):
            isin = rec["isin"]
            tid = f"{isin}|{rec['shp_date']}"
            n = _insert(cur, _tbl(prefix, "pledge_quarter"), {
                "tracker_id": tid,
                "fact_key": md5_fact_key("pledge_quarter", isin, rec["shp_date"]),
                "isin": isin, "company": rec.get("symbol"),
                "quarter_end": _iso_date(rec.get("shp_date")),
                "pledged_pct_of_promoter_holding": rec.get("promoter_pledge_pct"),
                "pledged_pct_of_company": rec.get("total_pledged_pct"),
                "promoter_holding_pct": rec.get("promoter_holding_pct"),
                "details": {"captured_on": rec.get("captured_on"), "source": rec.get("source")},
            })
            inserted["pledge_quarter"] += n

        # 6) SAST Reg 29 -> tracker_event (and filing link)
        for rec in _read_jsonl(root / "nse_sast.jsonl"):
            isin = rec["isin"]
            sha = rec["key"].split(":", 1)[-1][:12]
            tid = f"sast|{sha}"
            url = rec.get("attachment_url")
            filing_pk = _upsert_filing(
                cur, prefix, url=url, isin=isin, company=rec.get("company"),
                filed_on=_iso_date(rec.get("filed_at")),
                title=f"SAST {rec.get('reg_type') or 'Reg 29'}: {rec.get('acquirer_name') or ''}",
                attach_info=att.get(url) if url else None,
            )
            n = _insert(cur, _tbl(prefix, "tracker_event"), {
                "tracker_id": tid,
                "fact_key": md5_fact_key("sast", rec["key"]),
                "isin": isin, "company": rec.get("company") or rec.get("symbol"),
                "tracker": "promoter-trades" if rec.get("is_promoter") else "stake-sale",
                "event_on": _iso_date(rec.get("txn_to")),
                "headline": f"SAST {rec.get('reg_type') or 'Reg 29'}: {rec.get('acquirer_name') or ''}"[:300],
                "details": {"shares_acq": rec.get("shares_acq"), "shares_sale": rec.get("shares_sale"), "pct_after": rec.get("pct_after")},
            })
            inserted["tracker_event"] += n
            inserted["record_filing"] += _link_filing(cur, prefix, "tracker_event", tid, filing_pk)

    conn.commit()
    return dict(sorted(inserted.items()))
