"""Offline tests for nse_attachments text extraction and high-confidence field parsers."""
from prism_scrape import nse_attachments


def test_extract_amount_cr_conversions():
    assert nse_attachments.extract_amount_cr("Order worth Rs. 450.5 crore received") == 450.5
    assert nse_attachments.extract_amount_cr("Penalty of INR 25 lakh imposed") == 0.25
    assert nse_attachments.extract_amount_cr("Contract value ₹ 120 million") == 12.0
    assert nse_attachments.extract_amount_cr("No rupee amount here") is None


def test_extract_delivery_months():
    assert nse_attachments.extract_delivery_months("to be executed in 18 months") == 18
    assert nse_attachments.extract_delivery_months("completion period 2 years") == 24
    assert nse_attachments.extract_delivery_months("tomorrow") is None


def test_extract_credit_rating_and_esg_veto():
    cr = nse_attachments.extract_credit_rating(
        "Sub: Rating upgraded. CRISIL has upgraded the rating to CRISIL AA+ with Positive outlook. ESG Issues minimally relevant."
    )
    assert cr["agency"] == "CRISIL"
    assert cr["rating"] == "CRISIL AA+"
    assert cr["outlook"] == "Positive"
    assert cr["action"] == "Upgrade"

    # ESG rating subject must return empty dict
    assert nse_attachments.extract_credit_rating("Subject: ICRA ESG Rating assigned to the Company") == {}

    # Removed from credit watch must NOT report "Credit watch"
    off = nse_attachments.extract_credit_rating("Removed from Credit watch; reaffirmed [ICRA]A1+ Stable")
    assert off["agency"] == "ICRA"
    assert off["rating"] == "ICRA A1+"
    assert off["action"] == "Reaffirm"


def test_fetch_and_extract_caching_and_host_allowlist(tmp_path):
    calls = []

    def dl(url):
        calls.append(url)
        return b"<html><body><p>General Information About Company NSE Symbol ISIN</p></body></html>"

    ok_url = "https://nsearchives.nseindia.com/corporate/ixbrl/sample.html"
    bad_url = "https://evil.example.com/secret.pdf"
    r1 = nse_attachments.fetch_and_extract(
        [ok_url, bad_url], tmp_path / "cache", max_items=5, min_interval_s=0.0, downloader=dl
    )
    assert list(r1.keys()) == [ok_url]
    assert r1[ok_url]["content_from"] == "html"
    assert len(r1[ok_url]["content_md5"]) == 32
    assert calls == [ok_url]

    # Re-run reads cache without calling downloader again
    r2 = nse_attachments.fetch_and_extract(
        [ok_url], tmp_path / "cache", max_items=5, min_interval_s=0.0, downloader=dl
    )
    assert r2[ok_url]["content_md5"] == r1[ok_url]["content_md5"]
    assert calls == [ok_url]
