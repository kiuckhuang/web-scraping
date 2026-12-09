"""Unit tests for the browser page plumbing (fetch/extract/scrape/crawl/guard).

Complements test_browser_client.py (connection/session/SERP-breaker coverage)
by driving the page-handling code paths with fake Playwright pages — no
browser is launched and no network is touched. The in-page JS snippets cannot
execute offline; the fakes return what the real browser would return for the
given DOM, which is what the Python plumbing around them is responsible for.
"""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace

import bridge.browser_client as bc
import pytest
from playwright.async_api import Error as PlaywrightError

from bridge import ssrf


@pytest.fixture(autouse=True)
def _reset_browser_state(monkeypatch):
    """Keep module-level browser/session state from leaking between tests."""
    monkeypatch.setattr(bc, "_browser", None)
    monkeypatch.setattr(bc, "_playwright_ctx", None)
    monkeypatch.setattr(bc, "_sessions", {})
    monkeypatch.setattr(bc, "_shared_context", None)
    monkeypatch.setattr(bc, "_timezone_id", None)
    monkeypatch.setattr(bc, "_timezone_resolved", True)  # no proxy lookups
    monkeypatch.setattr(bc, "_serp_breaker", {})
    ssrf.clear_dns_cache()
    yield
    ssrf.clear_dns_cache()


def _public_getaddrinfo(host, port=None, family=0, type=0, proto=0, flags=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def _mixed_getaddrinfo(host, port=None, family=0, type=0, proto=0, flags=0):
    if host.startswith("192.") or host == "localhost":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", 0))]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


class _FakeResponse:
    def __init__(self, status=200):
        self.status = status


class _FakeContext:
    """Isolated-context stand-in: not a named session, close is a no-op."""

    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _FakePage:
    """Fake Playwright page: dispatches the in-page JS on script substrings."""

    def __init__(self, url="https://example.com/", *, title="Page Title", text="visible text",
                 html="<html><body>raw</body></html>", main_html="<main><h1>Hi</h1><p>body</p></main>",
                 tables=None, waf=False, response_status=200, links=None):
        self.url = url
        self.title_text = title
        self.text = text
        self.html = html
        self.main_html = main_html
        self.tables = tables if tables is not None else []
        self.waf = waf
        self.waf_checks = 0
        self.response = _FakeResponse(response_status) if response_status is not None else None
        self.links = links or []
        self.goto_calls = []
        self.closed = False
        self.routed = None
        self.context = _FakeContext()

    async def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append(url)
        self.url = url
        return self.response

    async def title(self):
        return self.title_text

    async def inner_text(self, selector):
        return self.text

    async def content(self):
        return self.html

    async def wait_for_timeout(self, ms):
        # Flip a persistent WAF challenge after the first check so
        # _wait_for_waf's loop terminates deterministically.
        self.waf_checks += 1
        if self.waf_checks > 1:
            self.waf = False

    async def wait_for_selector(self, selector, timeout=None):
        return None

    async def route(self, pattern, handler):
        self.routed = (pattern, handler)

    async def evaluate(self, script, *args):
        if "challengeSelectors" in script:
            return self.waf
        if "querySelectorAll('table')" in script:
            return self.tables
        if "el.remove()" in script:
            return None
        if "main.innerHTML" in script:
            return self.main_html
        if "querySelectorAll('a[href]')" in script:
            return self.links
        return None

    async def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
#  fetch_page / extract_page shapes
# ---------------------------------------------------------------------------

def _ready(page):
    """A _new_page replacement that immediately yields `page`."""
    async def inner(session=None):
        return page
    return inner


def test_fetch_page_returns_fetch_shape(monkeypatch):
    page = _FakePage(text="hello world", html="<html><body>hi</body></html>")
    monkeypatch.setattr(bc, "_new_page", _ready(page))
    out = asyncio.run(bc.fetch_page("https://example.com/"))
    assert out == {
        "url": "https://example.com/",
        "title": "Page Title",
        "text": "hello world",
        "html": "<html><body>hi</body></html>",
        "status": 200,
    }
    assert page.goto_calls == ["https://example.com/"]


def test_fetch_page_without_response_keeps_status_none(monkeypatch):
    """Client-side redirect chains leave no navigation response — never
    fabricate a 200."""
    page = _FakePage(response_status=None)
    monkeypatch.setattr(bc, "_new_page", _ready(page))
    out = asyncio.run(bc.fetch_page("https://example.com/"))
    assert out["status"] is None


def test_fetch_page_flags_waf_challenge(monkeypatch):
    page = _FakePage(waf=False)
    page.waf = True  # stays challenging (wait_for_timeout only clears after a check)
    monkeypatch.setattr(bc, "WAF_WAIT", 0.0)
    monkeypatch.setattr(bc, "_new_page", _ready(page))
    out = asyncio.run(bc.fetch_page("https://example.com/"))
    assert out.get("waf_challenge") is True


def test_extract_page_returns_markdown_and_tables(monkeypatch):
    page = _FakePage(
        tables=[[["k", "v"], ["1", "2"]]],
        main_html="<main><h1>Title</h1><p>Some body content.</p></main>",
    )
    monkeypatch.setattr(bc, "NAV_DELAY", 0)
    monkeypatch.setattr(bc, "_new_page", _ready(page))
    out = asyncio.run(bc.extract_page("https://example.com/"))
    assert out["tables"] == [{"rows": [["k", "v"], ["1", "2"]]}]
    assert "# Title" in out["markdown"]
    assert out["status"] == 200


def test_extract_tables_caps_rows_and_count(monkeypatch):
    page = _FakePage()
    monkeypatch.setattr(bc, "_new_page", _ready(page))
    # The fake returns what the JS would: honour the Python-side caps here by
    # feeding an oversized table list through _extract_tables directly.
    big = [[str(i) for i in range(bc.MAX_TABLE_ROWS + 50)] for _ in range(25)]

    async def evaluate(script, *args):
        return big

    page.evaluate = evaluate
    out = asyncio.run(bc._extract_tables(page))
    assert len(out) == 20  # table cap
    assert len(out[0]["rows"]) == bc.MAX_TABLE_ROWS  # row cap


# ---------------------------------------------------------------------------
#  scrape() — mode dispatch + PlaywrightError fallback
# ---------------------------------------------------------------------------

def test_scrape_dispatches_on_mode(monkeypatch):
    calls = []

    async def fake_extract(url, session=None):
        calls.append(("extract", url, session))
        return {"markdown": "m"}

    async def fake_fetch(url, session=None):
        calls.append(("fetch", url, session))
        return {"html": "h"}

    monkeypatch.setattr(bc, "extract_page", fake_extract)
    monkeypatch.setattr(bc, "fetch_page", fake_fetch)
    assert asyncio.run(bc.scrape("https://a.com/", mode="extract", session="s")) == {"markdown": "m"}
    assert asyncio.run(bc.scrape("https://a.com/", mode="fetch")) == {"html": "h"}
    assert calls == [("extract", "https://a.com/", "s"), ("fetch", "https://a.com/", None)]


def test_scrape_falls_back_to_fetch_on_playwright_error(monkeypatch):
    async def fake_extract(url, session=None):
        raise PlaywrightError("target crashed")

    async def fake_fetch(url, session=None):
        return {"html": "recovered"}

    monkeypatch.setattr(bc, "extract_page", fake_extract)
    monkeypatch.setattr(bc, "fetch_page", fake_fetch)
    assert asyncio.run(bc.scrape("https://a.com/")) == {"html": "recovered"}


def test_scrape_reraises_when_fetch_fallback_also_fails(monkeypatch):
    async def fake_extract(url, session=None):
        raise PlaywrightError("target crashed")

    async def fake_fetch(url, session=None):
        raise PlaywrightError("also crashed")

    monkeypatch.setattr(bc, "extract_page", fake_extract)
    monkeypatch.setattr(bc, "fetch_page", fake_fetch)
    with pytest.raises(PlaywrightError):
        asyncio.run(bc.scrape("https://a.com/"))


# ---------------------------------------------------------------------------
#  SSRF request guard
# ---------------------------------------------------------------------------

class _FakeRoute:
    def __init__(self):
        self.continued = False
        self.aborted = None

    async def continue_(self):
        self.continued = True

    async def abort(self, reason):
        self.aborted = reason


def test_guard_request_allows_public_and_blocks_private(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _mixed_getaddrinfo)
    public_route, public_request = _FakeRoute(), SimpleNamespace(url="https://example.com/x")
    private_route, private_request = _FakeRoute(), SimpleNamespace(url="http://192.168.1.1/admin")
    inert_route, inert_request = _FakeRoute(), SimpleNamespace(url="data:text/html,hi")

    async def go():
        await bc._guard_request(public_route, public_request)
        await bc._guard_request(private_route, private_request)
        await bc._guard_request(inert_route, inert_request)

    asyncio.run(go())
    assert public_route.continued is True
    assert private_route.aborted == "blockedbyclient"
    assert inert_route.continued is True  # inert browser schemes carry no network authority


# ---------------------------------------------------------------------------
#  crawl_site — BFS, same-origin filtering, budget
# ---------------------------------------------------------------------------

def test_crawl_site_bfs_same_origin_only(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _public_getaddrinfo)
    root = _FakePage(url="https://example.com/", title="Root", text="root text",
                     links=["https://example.com/page2", "https://other.com/x", "https://example.com/"])
    second = _FakePage(url="https://example.com/page2", title="Page 2", text="p2 text")
    queue = [root, second]

    async def fake_new_page(session=None):
        return queue.pop(0)

    async def _noop():
        return None

    monkeypatch.setattr(bc, "_new_page", fake_new_page)
    monkeypatch.setattr(bc, "_close_page", lambda page: _noop())
    out = asyncio.run(bc.crawl_site("https://example.com/", depth=2, max_pages=10))
    assert out["count"] == 2
    assert [p["url"] for p in out["pages"]] == ["https://example.com/", "https://example.com/page2"]
    assert out["sitemap"] == ["https://example.com/", "https://example.com/page2"]
    assert out["pages"][0]["depth"] == 0 and out["pages"][1]["depth"] == 1
    # Cross-origin and self links were filtered out; page2 was crawled at depth 1.
    assert root.goto_calls == ["https://example.com/"]
    assert second.goto_calls == ["https://example.com/page2"]


def test_crawl_site_zero_budget_is_unlimited(monkeypatch):
    """CRAWL_MAX_SECONDS=0 means no wall-clock deadline — the crawl runs to
    completion (deadline is None)."""
    monkeypatch.setattr(bc, "CRAWL_MAX_SECONDS", 0)
    monkeypatch.setattr(socket, "getaddrinfo", _public_getaddrinfo)
    root = _FakePage(url="https://example.com/", title="Root", links=[])
    monkeypatch.setattr(bc, "_new_page", _ready(root))

    async def _noop():
        return None

    monkeypatch.setattr(bc, "_close_page", lambda page: _noop())
    out = asyncio.run(bc.crawl_site("https://example.com/", depth=1, max_pages=5))
    assert out["count"] == 1


def test_crawl_site_text_is_capped(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _public_getaddrinfo)
    root = _FakePage(url="https://example.com/", text="x" * 5000, links=[])
    monkeypatch.setattr(bc, "_new_page", _ready(root))

    async def _noop():
        return None

    monkeypatch.setattr(bc, "_close_page", lambda page: _noop())
    out = asyncio.run(bc.crawl_site("https://example.com/", depth=1, max_pages=5))
    assert len(out["pages"][0]["text"]) == 2000


# ---------------------------------------------------------------------------
#  shutdown
# ---------------------------------------------------------------------------

def test_shutdown_closes_browser_and_clears_sessions(monkeypatch):
    class FakeBrowser:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    class FakeCtx:
        def __init__(self):
            self.stopped = False

        async def stop(self):
            self.stopped = True

    invalidated = []
    browser, ctx = FakeBrowser(), FakeCtx()
    monkeypatch.setattr(bc, "_browser", browser)
    monkeypatch.setattr(bc, "_playwright_ctx", ctx)
    monkeypatch.setattr(bc, "_sessions", {"s": object()})
    monkeypatch.setattr(bc, "_session_invalidator", lambda name: invalidated.append(name))

    asyncio.run(bc.shutdown())
    assert browser.closed and ctx.stopped
    assert bc._browser is None and bc._playwright_ctx is None
    assert bc._sessions == {}
    assert invalidated == [None]  # cache invalidation for the dropped sessions
