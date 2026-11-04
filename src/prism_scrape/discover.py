"""List the JSON and XHR calls a JavaScript page makes.

Headless Playwright only. The page URL is checked before the browser starts,
and each captured call is checked again so an internal address the page
requested is not returned for someone else to fetch. There is no login, no
cookie jar, and no attempt to solve a CAPTCHA: a challenge page is reported
as blocked along with whatever calls were already visible.
"""
from __future__ import annotations

import asyncio

from prism_scrape.ssrf import ScrapeError, assert_public_url

_SKIP_HOSTS = ("google-analytics", "googletagmanager", "doubleclick", "google.com/ccm")
_API_TYPES = {"xhr", "fetch"}
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_BLOCK = (
    "captcha", "are you a robot", "access denied", "verify you are human",
    "just a moment", "enable javascript and cookies",
)


async def _playwright_browser():
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise ScrapeError(
            "playwright is not installed; Data_Prism's environment already has it, "
            "or install prism-scrape[discover]") from exc
    manager = await async_playwright().start()
    browser = await manager.chromium.launch(headless=True)

    async def close():
        await browser.close()
        await manager.stop()

    return browser, close


async def _discover(url: str, opener, settle_ms: int) -> dict:
    browser, close = await opener()
    try:
        context = await browser.new_context(
            user_agent=_UA, locale="en-IN", viewport={"width": 1400, "height": 900})
        page = await context.new_page()
        found: list[dict] = []

        def on_request(req):
            if getattr(req, "resource_type", "") not in _API_TYPES:
                return
            target = req.url
            if any(host in target for host in _SKIP_HOSTS):
                return
            try:
                assert_public_url(target)
            except ScrapeError:
                return
            item = {
                "url": target,
                "method": getattr(req, "method", "GET"),
                "resource_type": req.resource_type,
            }
            if item not in found and len(found) < 50:
                found.append(item)

        page.on("request", on_request)
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        if settle_ms:
            await page.wait_for_timeout(settle_ms)
        try:
            text = await page.inner_text("body")
        except Exception:  # noqa: BLE001 - a closed or empty document is just no text
            text = ""
        await page.close()
        lowered = " ".join(text.split()).lower()
        return {
            "url": url,
            "blocked": any(marker in lowered for marker in _BLOCK),
            "endpoints": found,
        }
    finally:
        await close()


def discover_endpoints(url: str, *, opener=None, settle_ms: int = 4000) -> dict:
    """{url, blocked, endpoints: [{url, method, resource_type}]}.

    opener is the test seam. Production launches headless Chromium and passes
    no storage state and no credentials.
    """
    assert_public_url(url)
    return asyncio.run(_discover(url, opener or _playwright_browser, settle_ms))
