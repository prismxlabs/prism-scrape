import pytest

from prism_scrape import ScrapeError, discover_endpoints


class _Req:
    def __init__(self, url, resource_type, method="GET"):
        self.url = url
        self.resource_type = resource_type
        self.method = method


class _Page:
    def __init__(self, requests, body):
        self._requests = requests
        self._body = body
        self._handlers = {}

    def on(self, event, fn):
        self._handlers.setdefault(event, []).append(fn)

    async def goto(self, url, **kwargs):
        for req in self._requests:
            for fn in self._handlers.get("request", []):
                fn(req)

    async def wait_for_timeout(self, ms):
        return None

    async def inner_text(self, selector):
        return self._body

    async def close(self):
        return None


class _Browser:
    def __init__(self, page):
        self.page = page
        self.kwargs = None

    async def new_context(self, **kwargs):
        self.kwargs = kwargs
        return self

    async def new_page(self):
        return self.page


def test_metadata_address_never_opens_a_browser():
    def opener():
        raise AssertionError("browser opened")

    with pytest.raises(ScrapeError):
        discover_endpoints("http://169.254.169.254/latest/meta-data/", opener=opener)


def test_lists_xhr_and_drops_internal_analytics_and_scripts():
    page = _Page([
        _Req("https://example.com/api/quote-equity?symbol=RELIANCE", "xhr"),
        _Req("https://www.google-analytics.com/g/collect", "xhr"),
        _Req("http://127.0.0.1/secret", "fetch"),
        _Req("https://example.com/app.js", "script"),
        _Req("https://example.com/api/marketStatus", "fetch", "POST"),
    ], "NIFTY 50 23,810.85")
    browser = _Browser(page)
    opened = {"n": 0}

    async def opener():
        opened["n"] += 1

        async def close():
            return None

        return browser, close

    found = discover_endpoints("https://example.com/", opener=opener, settle_ms=0)
    assert opened["n"] == 1
    assert found["blocked"] is False
    assert found["endpoints"] == [
        {"url": "https://example.com/api/quote-equity?symbol=RELIANCE",
         "method": "GET", "resource_type": "xhr"},
        {"url": "https://example.com/api/marketStatus",
         "method": "POST", "resource_type": "fetch"},
    ]
    assert "storage_state" not in browser.kwargs
    assert "extra_http_headers" not in (browser.kwargs or {})


def test_captcha_is_reported_and_not_retried():
    page = _Page([_Req("https://example.com/api/quote-equity", "fetch")],
                 "Verify you are human to continue")
    browser = _Browser(page)

    async def opener():
        async def close():
            return None
        return browser, close

    found = discover_endpoints("https://example.com/", opener=opener, settle_ms=0)
    assert found["blocked"] is True
    assert len(found["endpoints"]) == 1
