"""Offline tests for the 13-tracker rule-based announcement classifier."""
from prism_scrape.nse_classify import TRACKER_NAMES, classify_announcement, extract_fiscal_period


def test_all_13_trackers_defined():
    assert len(TRACKER_NAMES) == 13
    assert set(TRACKER_NAMES) == {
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
    }


def test_govt_order_multi_tagged_orders_and_govt_contracts():
    res = classify_announcement(
        "Bagging/Receiving of orders/contracts",
        "Company has received a Letter of Award from RVNL (Indian Railways) worth Rs 450 crore.",
    )
    assert "orders" in res.trackers
    assert "government_contracts" in res.trackers
    assert res.primary_tracker == "orders"


def test_private_order_not_govt_contract():
    res = classify_announcement(
        "Bagging/Receiving of orders/contracts",
        "Alpha Ltd has received a purchase order worth Rs 25 crore from a private retail chain.",
    )
    assert res.trackers == ("orders",)


def test_newspaper_veto_blocks_results_and_noise():
    res = classify_announcement(
        "Copy of Newspaper Publication",
        "Newspaper Publication of Unaudited Financial Results for Q3 FY27",
    )
    assert "results" not in res.trackers
    assert res.trackers == ()


def test_representation_agreement_not_presentation():
    res = classify_announcement("Updates", "Execution of Representation Agreement with partner")
    assert res.doc_type == "announcement"
    assert "guidance" not in res.trackers


def test_esg_rating_vetoed_from_credit_ratings():
    esg = classify_announcement(
        "Credit Rating",
        "Subject: ICRA ESG Rating assigned to the Company",
    )
    assert "ratings" not in esg.trackers

    cr = classify_announcement(
        "Credit Rating",
        "CRISIL has upgraded the long-term rating to CRISIL AA+ with Stable outlook. ESG Issues minimally relevant.",
    )
    assert "ratings" in cr.trackers


def test_all_remaining_trackers_match():
    assert "results" in classify_announcement(
        "Outcome of Board Meeting",
        "Board approved unaudited financial results for the quarter ended December 31, 2026.",
    ).trackers
    assert "ownership" in classify_announcement(
        "Shareholding Pattern", "Submission of shareholding pattern under Regulation 31."
    ).trackers
    assert "pledges" in classify_announcement(
        "Updates", "Disclosure of release of pledge under Regulation 31(2)."
    ).trackers
    assert "ma" in classify_announcement(
        "Acquisition", "Board approved acquisition of 100% stake via Share Purchase Agreement."
    ).trackers
    assert "guidance" in classify_announcement(
        "Analysts/Institutional Investor Meet/Con. Call Updates",
        "Transcript of Q3 FY27 earnings call discussing revenue outlook.",
    ).trackers
    assert "fundraises" in classify_announcement(
        "Fund Raising", "Allotment of equity shares under Qualified Institutions Placement (QIP)."
    ).trackers
    assert "approvals" in classify_announcement(
        "Updates", "Company received final approval from USFDA for its ANDA filing."
    ).trackers
    assert "capex" in classify_announcement(
        "Updates", "Commencement of commercial production at new greenfield manufacturing plant."
    ).trackers
    assert "governance" in classify_announcement(
        "Change in Directors/KMP/Auditor", "Resignation of Chief Financial Officer."
    ).trackers
    assert "legal" in classify_announcement(
        "Updates", "Receipt of GST demand notice and penalty order from tax authority."
    ).trackers


def test_fiscal_period_extraction():
    assert extract_fiscal_period("Financial results for Q1 FY26") == "Q1FY2026"
    assert extract_fiscal_period("Quarter ended June 30, 2025") == "Q1FY2026"
    assert extract_fiscal_period("Quarter ended March 31, 2026") == "Q4FY2026"
    assert extract_fiscal_period("No period mentioned") is None
