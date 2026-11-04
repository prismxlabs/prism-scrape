"""Bright Data then Firecrawl, with the daily ledger instead of a process counter."""
import pytest
import requests

import prism_scrape.transport as transport
from prism_scrape.budget import spent
from prism_scrape.ssrf import assert_public_url as real_assert
from prism_scrape.transport import FIRECRAWL_API, UNLOCKER_API, firecrawl, unlock


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"{self.status_code}")
            err.response = self
            raise err


def _fc(raw, status=200, ctype="text/html; charset=utf-8"):
    return _Resp(200, {"success": True, "data": {"rawHtml": raw, "metadata": {
        "statusCode": status, "contentType": ctype, "sourceURL": "https://example.com/p"}}})


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("PRISM_SCRAPE_STATE", str(tmp_path / "state.db"))
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
    monkeypatch.delenv("BRIGHTDATA_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_MAX_PER_PROCESS", raising=False)
    monkeypatch.setattr(transport, "assert_public_url", lambda url: None)


def _stub(monkeypatch, responses):
    calls = []

    def post(url, **kw):
        calls.append((url, kw))
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("prism_scrape.transport.requests.post", post)
    return calls


def test_binary_url_does_not_spend_a_credit(monkeypatch):
    calls = _stub(monkeypatch, [])
    with pytest.raises(RuntimeError, match="binary"):
        firecrawl("https://example.com/a/report.PDF")
    assert calls == [] and spent("fetcher", "firecrawl") == 0


def test_daily_cap_stops_the_second_fetcher_call(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_MAX_PER_PROCESS", "1")
    _stub(monkeypatch, [_fc("<p>1</p>"), _fc("<p>2</p>")])
    assert firecrawl("https://example.com/1").text == "<p>1</p>"
    with pytest.raises(RuntimeError, match="budget"):
        firecrawl("https://example.com/2")


def test_unlock_order_and_metadata_refusal(monkeypatch):
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "bd")
    calls = _stub(monkeypatch, [_Resp(502), _fc("<p>page</p>")])
    assert unlock("https://example.com/p").text == "<p>page</p>"
    assert calls[0][0] == UNLOCKER_API and calls[1][0] == FIRECRAWL_API
    monkeypatch.setattr(transport, "assert_public_url", real_assert)
    calls.clear()
    from prism_scrape.ssrf import ScrapeError
    with pytest.raises(ScrapeError):
        unlock("http://169.254.169.254/latest/meta-data/")
    assert calls == []
