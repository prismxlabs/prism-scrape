"""Table scrape: HTML tables, pagination, and the page walk.

Spectra's scrape_page and any fetcher that wants rows import this. Fetching
stays with the caller so the chat lane and a test double can both supply the
page. A JavaScript page with no table can pass a discover callable; that
lists JSON/XHR endpoints and does not log in or solve a CAPTCHA.
"""
from __future__ import annotations

import html as html_mod
import re
import time
import urllib.parse
from html.parser import HTMLParser

MAX_PAGES = 10               # pages one call follows (the first page plus its "next" links)
MAX_TABLES = 8               # tables reported per call
MAX_ROWS = 5000              # rows kept per table across pages
MAX_CELL = 300               # characters kept per cell
MIN_ROWS = 2                 # a "table" of fewer data rows is layout, not data
TEXT_CHARS = 20000           # page text returned when a page has no data table
PAGE_PAUSE_S = 0.5           # between pages of one site
_JS_PAGE = re.compile(r"(?i)<script[^>]+src=")
_NEXT_TEXT = re.compile(r"^\s*(next|next page|next »|next ›|older|more results|›|»|>|>>)\s*$", re.I)


# --------------------------------------------------------------------------- parse

_SPLIT_DIGITS = re.compile(r"(?<![\w.,])(?:[\d.,] ){3,}[\d.,](?![\w.,])")


def _clean(s: str) -> str:
    s = html_mod.unescape(" ".join(s.split()))
    # a ticker drawn one character per element ("2 3 , 8 1 0 . 8 5") reads back as one number
    s = _SPLIT_DIGITS.sub(lambda m: m.group(0).replace(" ", ""), s)
    return s[:MAX_CELL]


class _Tables(HTMLParser):
    """Every <table> as rows of (text, rowspan, colspan, is_header), with the nearest heading or caption before it.
    Nested tables are their own tables; their text does not leak into the outer cell."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[dict] = []
        self._stack: list[dict] = []
        self._cell: list[str] | None = None
        self._heading = ""
        self._in_heading = False
        self._head_buf: list[str] = []
        self._skip = 0
        self.links: list[tuple[str, str, str]] = []      # (href, rel, text)
        self._a: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
            return
        if tag in ("h1", "h2", "h3", "h4", "caption"):
            self._in_heading, self._head_buf = True, []
        if tag == "table":
            self._stack.append({"title": self._heading, "rows": [], "row": None})
        elif self._stack:
            t = self._stack[-1]
            if tag == "tr":
                t["row"] = []
            elif tag in ("td", "th") and t["row"] is not None:
                self._cell = []
                t["cur"] = (tag == "th", _span(a.get("rowspan")), _span(a.get("colspan")))
            elif tag == "br" and self._cell is not None:
                self._cell.append(" ")
        if tag == "a":
            self._a = {"href": a.get("href") or "", "rel": (a.get("rel") or "").lower(),
                       "label": (a.get("aria-label") or a.get("title") or ""), "text": []}
        if tag == "link" and "next" in (a.get("rel") or "").lower() and a.get("href"):
            self.links.append((a["href"], "next", ""))

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg"):
            self._skip = max(0, self._skip - 1)
            return
        if tag in ("h1", "h2", "h3", "h4", "caption") and self._in_heading:
            self._in_heading = False
            text = _clean(" ".join(self._head_buf))
            if text:
                self._heading = text
                if tag == "caption" and self._stack:
                    self._stack[-1]["title"] = text
        if not self._stack:
            if tag == "a":
                self._end_a()
            return
        t = self._stack[-1]
        if tag in ("td", "th") and self._cell is not None and t.get("row") is not None:
            is_h, rs, cs = t.pop("cur", (False, 1, 1))
            t["row"].append((_clean(" ".join(self._cell)), rs, cs, is_h))
            self._cell = None
        elif tag == "tr" and t.get("row") is not None:
            if t["row"]:
                t["rows"].append(t["row"])
            t["row"] = None
        elif tag == "table":
            self.tables.append(self._stack.pop())
        if tag == "a":
            self._end_a()

    def _end_a(self):
        if self._a is not None:
            self.links.append((self._a["href"], self._a["rel"], _clean(" ".join(self._a["text"])) or self._a["label"]))
            self._a = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_heading:
            self._head_buf.append(data)
        if self._cell is not None:
            self._cell.append(data)
        if self._a is not None:
            self._a["text"].append(data)


def _span(v) -> int:
    try:
        return max(1, min(int(str(v).strip()), 50))
    except (TypeError, ValueError):
        return 1


def _grid(rows: list[list[tuple]]) -> tuple[list[list[str]], list[bool]]:
    """Expand rowspan/colspan into a rectangular grid; also whether each grid row was all header cells."""
    grid: list[list[str]] = []
    header: list[bool] = []
    carry: dict[tuple[int, int], str] = {}          # (row, col) -> text spilled down by a rowspan
    for r, cells in enumerate(rows):
        line: list[str] = []
        col = 0
        for text, rs, cs, _h in cells:
            while (r, col) in carry:
                line.append(carry.pop((r, col)))
                col += 1
            for k in range(cs):
                line.append(text)
                for d in range(1, rs):
                    carry[(r + d, col + k)] = text
            col += cs
        while (r, col) in carry:
            line.append(carry.pop((r, col)))
            col += 1
        grid.append(line)
        header.append(bool(cells) and all(c[3] for c in cells if c[0].strip()) and any(c[3] for c in cells))
    width = max((len(x) for x in grid), default=0)
    return [x + [""] * (width - len(x)) for x in grid], header


_NUMERIC = re.compile(r"^[\s₹$%(),.+\-–0-9]*\d[\s₹$%(),.+\-–0-9a-zA-Z]{0,6}$")


def _wordy(row: list[str]) -> bool:
    """Every non-empty cell is text, none a number."""
    cells = [c for c in row if c.strip()]
    return bool(cells) and not any(_NUMERIC.match(c) for c in cells)


def _columns(names: list[str]) -> list[str]:
    out, seen = [], {}
    for i, n in enumerate(names):
        n = n or f"col_{i + 1}"
        if n in seen:
            seen[n] += 1
            n = f"{n} ({seen[n]})"
        else:
            seen[n] = 1
        out.append(n)
    return out


def _sections(rows: list[list[tuple]]) -> tuple[list[list[tuple]], list[str]]:
    """Drop rows that are one cell spanning the table ("Nov 03, 2026" over that day's releases) and return, for
    each kept row, the label of the section it sits under ('' before the first)."""
    width = max((sum(c[2] for c in r) for r in rows), default=0)
    kept, labels, cur = [], [], ""
    for r in rows:
        if width > 1 and len(r) == 1 and r[0][2] >= width and r[0][0].strip():
            cur = r[0][0]
            continue
        kept.append(r)
        labels.append(cur)
    return kept, labels


def parse_tables(html: str) -> tuple[list[dict], list[tuple[str, str, str]]]:
    """([{title, columns, rows}], links) for every data table on the page (layout tables dropped)."""
    p = _Tables()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - a malformed page keeps whatever parsed
        pass
    out = []
    for t in p.tables:
        raw, labels = _sections(t["rows"])
        grid, hdr = _grid(raw)
        if not grid or len(grid[0]) < 2:
            continue
        n_head = 0
        while n_head < len(hdr) and hdr[n_head]:
            n_head += 1
        if not n_head and len(grid) > 2 and _wordy(grid[0]) and not _wordy(grid[1]):
            n_head = 1                    # a <td> header row: words over a row that carries numbers
        if n_head:
            cols = [" / ".join(dict.fromkeys(x for x in (grid[i][j] for i in range(n_head)) if x))
                    for j in range(len(grid[0]))]
        else:
            cols = [""] * len(grid[0])
        body = [(lab, r) for lab, r in zip(labels[n_head:], grid[n_head:]) if any(c.strip() for c in r)]
        if len(body) < MIN_ROWS:
            continue
        if any(lab for lab, _ in body):
            cols, rows = ["Section"] + cols, [[lab] + r for lab, r in body]
        else:
            rows = [r for _, r in body]
        out.append({"title": t["title"], "columns": _columns(cols), "rows": rows})
    return out, p.links


def next_page(links: list[tuple[str, str, str]], base: str, seen: set[str]) -> str | None:
    """The page's own "next" link on the same host, not visited yet; None when there is none."""
    host = urllib.parse.urlparse(base).hostname
    for href, rel, text in links:
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        if "next" not in rel.split() and not _NEXT_TEXT.match(text or ""):
            continue
        url = urllib.parse.urljoin(base, href).split("#")[0]
        if urllib.parse.urlparse(url).hostname != host or url in seen:
            continue
        return url
    return None


# --------------------------------------------------------------------------- the whole scrape

def scrape(url: str, max_pages: int = 1, table: str = "", *, fetch, pause: float = PAGE_PAUSE_S,
           fetch_rendered=None, discover=None, html_to_text, blocked_exc: type[Exception] = Exception) -> dict:
    """{pages, tables, text, notes}. `discover`, when set, runs only if the page is JavaScript and has no table.

    discover(url) -> {blocked, endpoints}. It must not log in or solve a CAPTCHA; a blocked
    result is written into the notes and left there.
    """
    max_pages = max(1, min(int(max_pages or 1), MAX_PAGES))
    want = (table or "").strip().lower()
    pages, notes, merged = [], [], []
    text = ""
    seen: set[str] = set()
    cur: str | None = url
    while cur and len(pages) < max_pages:
        seen.add(cur)
        try:
            html, via = fetch(cur)
        except blocked_exc as e:
            notes.append(f"{cur}: {e} - not bypassed")
            break
        except Exception as e:  # noqa: BLE001
            notes.append(f"{cur}: fetch failed ({e})")
            break
        tables, links = parse_tables(html)
        if not tables and not pages and str(via).startswith("direct") and _JS_PAGE.search(html) and fetch_rendered is not None:
            try:
                html2, via2 = fetch_rendered(cur, render=True)
                t2, l2 = parse_tables(html2)
                if t2:
                    html, via, tables, links = html2, via2, t2, l2
                else:
                    notes.append(f"rendered with {via2}: still no HTML table")
            except Exception as e:  # noqa: BLE001
                notes.append(f"rendering fetch failed ({e})")
        if not tables and not pages and _JS_PAGE.search(html) and discover is not None:
            try:
                found = discover(cur)
            except Exception as e:  # noqa: BLE001
                notes.append(f"endpoint discovery failed ({e})")
            else:
                urls = [ep.get("url") for ep in found.get("endpoints") or [] if ep.get("url")]
                if urls:
                    notes.append("JSON/XHR endpoints: " + ", ".join(urls[:8]))
                if found.get("blocked"):
                    notes.append("endpoint discovery saw a login or CAPTCHA and did not try to pass it")
        pages.append({"url": cur, "via": via})
        if want:
            tables = [t for t in tables if want in (t["title"] + " " + " ".join(t["columns"])).lower()]
        for t in tables:
            same = next((m for m in merged if m["columns"] == t["columns"]), None)
            if same is not None and len(pages) > 1:
                room = MAX_ROWS - len(same["rows"])
                same["rows"] += t["rows"][:max(0, room)]
                same["pages"] += 1
            elif len(merged) < MAX_TABLES:
                merged.append({**t, "rows": t["rows"][:MAX_ROWS], "pages": 1})
        if not tables and len(pages) == 1:
            text = html_to_text(html)[:TEXT_CHARS]
            if str(via).startswith("direct") and _JS_PAGE.search(html) and not any("render" in n for n in notes):
                notes.append("no HTML table on the page; its figures may be drawn by JavaScript, which a direct "
                             "fetch does not run (a rendering scraper key would)")
        nxt = next_page(links, cur, seen)
        if nxt and len(pages) >= max_pages:
            notes.append(f"stopped at {max_pages} page(s); the site has more (next: {nxt})")
        cur = nxt
        if cur and len(pages) < max_pages and pause:
            time.sleep(pause)
    for m in merged:
        if len(m["rows"]) >= MAX_ROWS:
            notes.append(f"table {m['title'] or m['columns'][0]!r} capped at {MAX_ROWS} rows")
    return {"pages": pages, "tables": merged, "text": text, "notes": notes}


def _cell(s: str) -> str:
    return s.replace("|", "/").replace("[", "(").replace("]", ")")


def render(res: dict, csv_paths: list[str], preview_rows: int = 15) -> str:
    """The tool's text: what was read, each table's shape and first rows, the CSV paths, and what was not done."""
    pages = res["pages"]
    out = [f"SCRAPED {len(pages)} page(s): " + ", ".join(p["url"] for p in pages[:MAX_PAGES])
           + (" (via " + ", ".join(sorted({p['via'] for p in pages})) + ")" if pages else "")]
    for i, t in enumerate(res["tables"]):
        out.append(f"\nTABLE {i + 1}: {_cell(t['title']) or '(untitled)'} - {len(t['rows'])} rows x "
                   f"{len(t['columns'])} columns" + (f", joined across {t['pages']} pages" if t["pages"] > 1 else ""))
        out.append("| " + " | ".join(_cell(c) for c in t["columns"]) + " |")
        for r in t["rows"][:preview_rows]:
            out.append("| " + " | ".join(_cell(c) for c in r) + " |")
        if len(t["rows"]) > preview_rows:
            out.append(f"... {len(t['rows']) - preview_rows} more rows in the CSV")
        if i < len(csv_paths) and csv_paths[i]:
            out.append(f"CSV: {csv_paths[i]}")
    if not res["tables"] and res["text"]:
        out.append("\nNo data table on the page. Page text:\n" + res["text"])
    if not pages:
        out.append("Nothing was fetched.")
    if res["notes"]:
        out.append("\nNOTES: " + "; ".join(res["notes"]))
    return "\n".join(out)
