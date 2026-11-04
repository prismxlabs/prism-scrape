from prism_scrape import ScrapeError, assert_public_url


def _blocked(url):
    try:
        assert_public_url(url)
    except ScrapeError:
        return
    raise AssertionError(url)


def test_blocks_internal_and_non_web_targets():
    for url in (
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        "http://localhost/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://0.0.0.0/",
        "http://100.64.0.1/",
        "file:///etc/passwd",
        "ftp://example.com/",
        "http://example.com:22/",
        "http://example.com:6379/",
    ):
        _blocked(url)


def test_allows_a_public_url():
    assert_public_url("https://example.com/")
    assert_public_url("http://example.com/path")
