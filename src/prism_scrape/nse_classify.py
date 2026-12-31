"""Deterministic 13-tracker rule-based classifier for NSE filings.

Reuses the verified regex rules from Data_Prism:
- `nse_filings.py` (FIL-01): `doc_type`, `_RE_NEWSPAPER` veto on results,
  `\\bpresentation` word boundary, `_fiscal_period`.
- `order_disclosure.py` (ORD-01): `TITLE_CATEGORY`, `TITLE_WORDS`,
  `PRESS_ORDER_WORDS`, `PRESS_NOT`, `PRESS_TITLE`, `CONTENT_INSTRUMENT`,
  `CONTENT_AWARD`, `CONTENT_VALUE`.
- `credit_rating_extract.py`: `_ESG` subject veto so ESG ratings are not
  routed as credit ratings.

Multi-tag output: a single announcement can route to more than one tracker
(for example, a railway order routes to both ``orders`` and
``government_contracts``). Unmatched noise (newspaper clippings, trading
window closures, share certificate losses) returns an empty tracker list.

Pure Python, no network or database access.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

CLASSIFIER_VERSION = "trackers-clf-1.0"

TRACKER_NAMES: tuple[str, ...] = (
    "orders",
    "government_contracts",
    "results",
    "ownership",
    "pledges",
    "ma",
    "guidance",
    "ratings",
    "fundraises",
    "approvals",
    "capex",
    "governance",
    "legal",
)

# ── Shared doc_type / fiscal period helpers (from FIL-01 nse_filings.py) ────────
_RE_NEWSPAPER = re.compile(r"newspaper", re.I)

_DOC_TYPE_RULES = (
    ("transcript", re.compile(r"transcript", re.I), None),
    # \b prevents "Representation Agreement" from matching as an investor deck.
    ("presentation", re.compile(r"\bpresentation|investor meet|analysts?[ /]meet|investor day", re.I), None),
    ("annual_report", re.compile(r"annual report", re.I), None),
    (
        "quarterly_result",
        re.compile(r"financial results?|results for the (quarter|half|year)|(un)?audited results?", re.I),
        _RE_NEWSPAPER,
    ),
)

_MONTH_Q = {6: ("Q1", 1), 9: ("Q2", 1), 12: ("Q3", 1), 3: ("Q4", 0)}
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    )
}


def detect_doc_type(category: str, summary: str) -> str:
    text = f"{summary} {category}".lower()
    for label, rx, veto in _DOC_TYPE_RULES:
        if rx.search(text) and not (veto and veto.search(text)):
            return label
    return "announcement"


def extract_fiscal_period(text: str) -> str | None:
    """'Q1 FY26' / 'quarter ended June 30, 2025' -> 'Q1FY2026'. None when unclear."""
    low = (text or "").lower()
    m = re.search(r"\bq([1-4])\s*[-' ]?fy\s*'?(\d{2,4})", low)
    if m:
        y = int(m.group(2))
        return f"Q{m.group(1)}FY{y if y > 100 else 2000 + y}"
    m = re.search(
        r"(?:quarter|half year|period)[a-z ]{0,30}ended[^a-z0-9]{0,5}"
        r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+)?([a-z]{3})[a-z]*[ ,.]+(?:\d{1,2}[ ,.]+)?(\d{4})",
        low,
    )
    if m:
        mon = _MONTHS.get(m.group(2))
        if mon in _MONTH_Q:
            q, off = _MONTH_Q[mon]
            return f"{q}FY{int(m.group(3)) + off}"
    return None


# ── Orders + Government Contracts (from ORD-01 order_disclosure.py) ─────────────
_ORDER_TITLE_CAT = re.compile(
    r"bagging/receiving of orders|award_of_order_receipt_of_order", re.I
)
_ORDER_TITLE_WORDS = re.compile(
    r"bagging|receipt of order|award of order|order received|work order|purchase order|"
    r"letter of award|\bLOA\b|\bLOI\b|contract award|award of contract|significant order|"
    r"order win|orders? worth|secures? (?:an? )?order|bags? (?:an? )?order|"
    r"wins? (?:an? )?order|new order|order intake|receives? (?:an? )?order|"
    r"received (?:an? |the )?(?:order|contract)",
    re.I,
)
_ORDER_INSTRUMENT = re.compile(
    r"letter of award|\bLOA\b|notification of award|\bNOA\b|letter of intent|\bLOI\b|"
    r"letter of acceptance|work order|purchase order",
    re.I,
)
_ORDER_VALUE = re.compile(
    r"order value|value of (?:the )?(?:order|contract)|contract value|"
    r"consideration or size|worth\s+(?:rs\.?|inr|₹)",
    re.I,
)
_PRESS_ORDER_WORDS = re.compile(
    r"\b(wins?|bags?|bagged|secures?|secured|awarded|award|orders?|contracts?|"
    r"to deliver|to supply|selected by|letter of|LoA|LoI|work order|purchase order)\b",
    re.I,
)
_PRESS_NOT = re.compile(
    r"results?\b|financial performance|quarter|investor|earnings|appoint|AGM|dividend|"
    r"credit rating|board meeting",
    re.I,
)
_PRESS_TITLE = re.compile(r'titled\s*["“](.{0,220})', re.I)

_GOVT_COUNTERPARTY = re.compile(
    r"\b(ministry of|government of india|govt\.? of india|state government|govt\.? of [a-z]+|"
    r"indian railways?|south(?:ern)? railway|north(?:ern)? railway|east(?:ern)? railway|"
    r"west(?:ern)? railway|central railway|\bRVNL\b|\bIRCON\b|\bIRCTC\b|\bRITES\b|"
    r"\bNHAI\b|\bMoRTH\b|\bMoD\b|ministry of defence|indian army|indian navy|indian air force|"
    r"\bDRDO\b|\bHAL\b|hindustan aeronautics|\bBEL\b|bharat electronics|\bBDL\b|"
    r"\bBEML\b|\bBHEL\b|\bNTPC\b|\bPGCIL\b|power ?grid|\bNHPC\b|\bSJVN\b|\bNLC\b|"
    r"\bONGC\b|\bIOCL\b|\bBPCL\b|\bHPCL\b|\bGAIL\b|\bSAIL\b|\bCIL\b|coal india|"
    r"\bNBCC\b|\bEIL\b|\bAAI\b|airports authority|\bMES\b|military engineer|"
    r"municipal corporation|nagar nigam|smart city|\bPWD\b|public works department|"
    r"metro rail|\bDMRC\b|\bBMRCL\b|\bCMRL\b|\bMMRDA\b|\bUPPCL\b|\bMSEDCL\b|"
    r"\bTANGEDCO\b|\bTRANSCO\b|\bDISCOM\b|state electricity|water supply board|"
    r"\bJAL BOARD\b|\bISRO\b|\bNPCIL\b|\bBARC\b|\bBSNL\b|\bPSU\b|public sector undertaking|"
    r"government tender|government contract|central public sector)\b",
    re.I,
)

# ── Credit Ratings (with ESG veto from credit_rating_extract.py) ────────────────
_ESG_VETO = re.compile(
    r"(?:sub|subject)[^.]{0,120}\bESG\b|\bESG\s+rating(?!\s*s?\s*(?:issues|factors))|"
    r"\b(?:ICRA|CARE|CRISIL)\s+ESG\s+ratings?\b",
    re.I,
)
_RATING_CAT = re.compile(r"credit rating", re.I)
_RATING_TEXT = re.compile(
    r"\b(?:credit rating|ratings? (?:re-?affirmed|upgraded|downgraded|assigned|withdrawn)|"
    r"(?:CRISIL|ICRA|CARE|ACUITE|BRICKWORK|INFOMERICS|INDIA RATINGS)\b.{0,60}\b"
    r"(?:rating|AAA|AA[+-]?|BBB[+-]?|A[1-4][+-]?))",
    re.I,
)

# ── Remaining trackers ──────────────────────────────────────────────────────────
_RESULTS_CAT = re.compile(r"financial result|outcome of board meeting", re.I)
_RESULTS_TEXT = re.compile(
    r"financial results?|results for the (?:quarter|half|year)|(?:un)?audited results?|"
    r"standalone and consolidated.*results?",
    re.I,
)

_OWNERSHIP_CAT = re.compile(r"shareholding|insider trading|\bSAST\b|reg(?:ulation)?\.?\s*29", re.I)
_OWNERSHIP_TEXT = re.compile(
    r"\b(shareholding pattern|SAST|reg(?:ulation)?\.?\s*29|promoter group holding|"
    r"insider trading|PIT\b.*reg(?:ulation)?\.?\s*7|substantial acquisition)\b",
    re.I,
)

_PLEDGE_CAT = re.compile(r"pledge|encumbrance|reg(?:ulation)?\.?\s*31", re.I)
_PLEDGE_TEXT = re.compile(
    r"\b(pledge[ds]?|revocation of pledge|invocation of pledge|encumbrance|"
    r"release of pledge|reg(?:ulation)?\.?\s*31\s*\([12]\))\b",
    re.I,
)

_MA_CAT = re.compile(
    r"acquisition|amalgamation|merger|scheme of arrangement|demerger|divestment|"
    r"open offer|slump sale|takeover",
    re.I,
)
_MA_TEXT = re.compile(
    r"\b(acquisition of|acquired \d+%|\bmerger\b|amalgamation|scheme of arrangement|"
    r"demerger|open offer|slump sale|divestment|joint venture.{0,40}stake|"
    r"stake (?:acquisition|sale|purchase)|share purchase agreement)\b",
    re.I,
)

_GUIDANCE_TEXT = re.compile(
    r"\b(transcript|investor presentation|earnings call|con\.?\s*call|conference call|"
    r"analyst(?:s)?/institutional investor meet|investor day|guidance|revenue outlook|"
    r"margin outlook|fy\s?'?\d{2,4}\s+(?:guidance|target|outlook))\b",
    re.I,
)

_FUNDRAISE_CAT = re.compile(
    r"allotment of securit|fund ?rais|qualified institutions? placement|\bQIP\b|"
    r"preferential issue|rights issue|raising of funds|issue of securit",
    re.I,
)
_FUNDRAISE_TEXT = re.compile(
    r"\b(fund ?rais(?:e|ing)|allotment of (?:equity shares|warrants|ncds?|debentures|securities)|"
    r"\bQIP\b|qualified institutions? placement|preferential (?:issue|allotment)|"
    r"rights issue|non-convertible debentures?|\bNCDs?\b|\bFCCBs?\b|\bECBs?\b|"
    r"further public offer|\bFPO\b|share subscription|convertible warrants?|"
    r"issuance of (?:bonds|debentures|equity shares|securities))\b",
    re.I,
)

_APPROVAL_TEXT = re.compile(
    r"\b(USFDA|US\s*FDA|\bANDA\b|\bEIR\b|establishment inspection report|\bDCGI\b|\bCDSCO\b|"
    r"WHO[- ]GMP|environmental clearance|statutory approval|regulatory approval|"
    r"in[- ]principle approval|patent grant(?:ed)?|granted patent|marketing authori[sz]ation|"
    r"final approval from|tentative approval|licen[cs]e (?:granted|approval)|"
    r"drug approval|CE mark|product approval)\b",
    re.I,
)

_CAPEX_TEXT = re.compile(
    r"\b(capacity expansion|commencement of commercial production|commercial production|"
    r"commissioning of|\bCOD\b|commercial operation date|greenfield|brownfield|"
    r"new (?:plant|facility|manufacturing unit)|capital expenditure|\bcapex\b|"
    r"debottlenecking|expansion project|set(?:ting)? up (?:a )?(?:new )?(?:plant|unit|facility)|"
    r"installed capacity)\b",
    re.I,
)

_GOVERNANCE_CAT = re.compile(
    r"change in director|appointment|resignation|cessation|auditor|"
    r"key managerial personnel|\bKMP\b|shareholders? meeting|voting results|"
    r"corporate governance|reg(?:ulation)?\.?\s*27|reg(?:ulation)?\.?\s*44",
    re.I,
)
_GOVERNANCE_TEXT = re.compile(
    r"\b(change in (?:directors?|management|auditors?|kmp)|resignation of|"
    r"appointment of (?:managing director|ceo|cfo|company secretary|director|auditor|kmp)|"
    r"cessation of|voting results|scrutinizer'?s? report|\bAGM\b|\bEGM\b|postal ballot|"
    r"corporate governance report|reg(?:ulation)?\.?\s*27|reg(?:ulation)?\.?\s*44|"
    r"related party transaction|secretarial auditor)\b",
    re.I,
)

_LEGAL_CAT = re.compile(
    r"litigation|penalty|fine|regulatory action|dispute|tax demand|order.*authority|"
    r"enforcement|sebi.*order|insolvency|nclt",
    re.I,
)
_LEGAL_TEXT = re.compile(
    r"\b(litigation|arbitration|penalty(?: of)?|imposition of (?:fine|penalty)|"
    r"fine imposed|tax demand|\bGST\b\s*(?:demand|notice|order)|income[- ]tax\s*(?:demand|notice|order)|"
    r"show[- ]cause notice|demand notice|adjudication order|\bSEBI\b\s*(?:order|penalty|notice)|"
    r"\bNCLT\b|\bNCLAT\b|high court|supreme court|search and seizure|"
    r"enforcement directorate|\bED\b\s*(?:search|raid)|prosecution|\bFIR\b|"
    r"legal notice|pending litigation|dispute with|regulatory action|action taken by|"
    r"schedule iii.*litigation|order passed by)\b",
    re.I,
)

_NOISE_ONLY = re.compile(
    r"^(?:loss of share certificate|duplicate share certificate|trading window|"
    r"closure of trading window|newspaper publication|copy of newspaper)\b",
    re.I,
)


@dataclass(frozen=True)
class ClassificationResult:
    trackers: tuple[str, ...]
    primary_tracker: str | None
    reasons: dict[str, str]
    doc_type: str
    fiscal_period: str | None
    classifier_version: str = CLASSIFIER_VERSION


def _is_order(cat: str, summ: str) -> str | None:
    if _ORDER_TITLE_CAT.search(cat):
        return "order_title_category"
    if _ORDER_TITLE_WORDS.search(cat) or _ORDER_TITLE_WORDS.search(summ):
        return "order_words"
    if "press release" in cat.lower() or "press release" in summ.lower():
        m = _PRESS_TITLE.search(summ)
        q = m.group(1) if m else summ[:220]
        if _PRESS_ORDER_WORDS.search(q) and not _PRESS_NOT.search(q):
            if _ORDER_INSTRUMENT.search(summ) or _ORDER_VALUE.search(summ):
                return "press_release_order"
    if _ORDER_INSTRUMENT.search(summ) and _ORDER_VALUE.search(summ):
        return "instrument_and_value"
    return None


def classify_announcement(category: str, summary: str) -> ClassificationResult:
    """Classify one NSE corporate announcement into zero, one, or more of the 13 trackers."""
    cat = (category or "").strip()
    summ = (summary or "").strip()
    both = f"{cat} | {summ}"
    doc_type = detect_doc_type(cat, summ)
    fp = extract_fiscal_period(both)

    # Pure administrative noise (loss of certificate, trading window, newspaper clipping).
    if _NOISE_ONLY.search(cat) or (_RE_NEWSPAPER.search(cat) and not _ORDER_TITLE_CAT.search(cat)):
        if not _RATING_CAT.search(cat) and not _LEGAL_CAT.search(cat):
            return ClassificationResult((), None, {}, doc_type, fp)

    hits: list[str] = []
    reasons: dict[str, str] = {}

    def add(name: str, reason: str) -> None:
        if name not in reasons:
            hits.append(name)
            reasons[name] = reason

    order_reason = _is_order(cat, summ)
    if order_reason:
        add("orders", order_reason)
        if _GOVT_COUNTERPARTY.search(both):
            add("government_contracts", "govt_counterparty")

    if doc_type == "quarterly_result" or (
        _RESULTS_CAT.search(cat) and _RESULTS_TEXT.search(summ) and not _RE_NEWSPAPER.search(both)
    ):
        add("results", "results_filing")

    if _PLEDGE_CAT.search(cat) or _PLEDGE_TEXT.search(both):
        add("pledges", "pledge_keyword")

    if _OWNERSHIP_CAT.search(cat) or _OWNERSHIP_TEXT.search(both):
        add("ownership", "ownership_keyword")

    if _MA_CAT.search(cat) or _MA_TEXT.search(both):
        add("ma", "ma_keyword")

    if doc_type in ("transcript", "presentation") or _GUIDANCE_TEXT.search(both):
        add("guidance", f"guidance_{doc_type if doc_type in ('transcript', 'presentation') else 'keyword'}")

    if (_RATING_CAT.search(cat) or _RATING_TEXT.search(both)) and not _ESG_VETO.search(both):
        add("ratings", "credit_rating")

    if _FUNDRAISE_CAT.search(cat) or _FUNDRAISE_TEXT.search(both):
        add("fundraises", "fundraise_keyword")

    if _APPROVAL_TEXT.search(both):
        add("approvals", "approval_keyword")

    if _CAPEX_TEXT.search(both):
        add("capex", "capex_keyword")

    if _GOVERNANCE_CAT.search(cat) or _GOVERNANCE_TEXT.search(both):
        add("governance", "governance_keyword")

    if _LEGAL_CAT.search(cat) or _LEGAL_TEXT.search(both):
        add("legal", "legal_keyword")

    primary = hits[0] if hits else None
    return ClassificationResult(tuple(hits), primary, reasons, doc_type, fp)
