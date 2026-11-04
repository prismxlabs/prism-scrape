"""The polite GET lives in the shared package. A deterministic 4xx is not retried."""
import pytest
import requests

from prism_scrape.session import get, make_session


class _Resp:
    def __init__(self, status):
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(str(self.status_code))
            err.response = self
            raise err


def test_client_error_is_not_retried():
    calls = []

    class _Session:
        verify = True

        def get(self, url, **kw):
            calls.append(url)
            return _Resp(404)

    with pytest.raises(requests.HTTPError):
        get(_Session(), "https://example.com/missing", retries=3, sleep=lambda s: None)
    assert calls == ["https://example.com/missing"]


def test_make_session_sets_the_caller_user_agent():
    session = make_session("prism-test")
    assert session.headers["User-Agent"] == "prism-test"
