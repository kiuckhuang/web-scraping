"""Unit tests for the Camoufox browser client (bridge.bridge.browser_client).

Network-free: the Playwright entrypoints are faked, no browser is launched.
Run inside the bridge container or via CI / `make test-unit`.
"""

import asyncio

import bridge.browser_client as bc
import pytest


@pytest.fixture(autouse=True)
def _reset_browser_state(monkeypatch):
    """Keep module-level browser/session state from leaking between tests."""
    monkeypatch.setattr(bc, "_browser", None)
    monkeypatch.setattr(bc, "_playwright_ctx", None)
    monkeypatch.setattr(bc, "_sessions", {})
    monkeypatch.setattr(bc, "_shared_context", None)
    monkeypatch.setattr(bc, "_timezone_id", None)
    monkeypatch.setattr(bc, "_timezone_resolved", False)
    monkeypatch.setattr(bc, "_serp_breaker", {})


class _FakeBrowser:
    def __init__(self):
        self.connected = True
        self.contexts = []

    def is_connected(self):
        return self.connected


class _FakeFirefoxType:
    def __init__(self, recorder):
        self._recorder = recorder

    async def connect(self, ws_url, **kwargs):
        self._recorder["connect"] = ws_url
        return _FakeBrowser()


class _FakePlaywright:
    def __init__(self, recorder):
        self.firefox = _FakeFirefoxType(recorder)

    async def stop(self):
        pass


@pytest.fixture
def fake_playwright(monkeypatch):
    recorder = {}

    class _FakePlaywrightFactory:
        async def start(self):
            return _FakePlaywright(recorder)

    monkeypatch.setattr(bc, "async_playwright", _FakePlaywrightFactory)
    return recorder


def test_get_browser_uses_firefox_connect(fake_playwright, monkeypatch):
    monkeypatch.setattr(bc, "CAMOUFOX_WS_URL", "ws://camoufox:9222/browser")

    browser = asyncio.run(bc._get_browser())

    assert fake_playwright["connect"] == "ws://camoufox:9222/browser"
    assert browser.is_connected() is True


def test_get_browser_reuses_connection(fake_playwright):
    asyncio.run(bc._get_browser())
    first_endpoint = fake_playwright["connect"]
    asyncio.run(bc._get_browser())
    # Only one websocket connect for repeated calls.
    assert fake_playwright["connect"] == first_endpoint


def test_camoufox_health_tcp_probe(monkeypatch):
    """Health is a TCP connect; a closed port must report unhealthy."""
    monkeypatch.setattr(bc, "CAMOUFOX_WS_URL", "ws://127.0.0.1:1/browser")  # nothing listens on port 1
    def refused(*args, **kwargs):
        raise OSError("connection refused")
    monkeypatch.setattr(bc.socket, "create_connection", refused)
    assert asyncio.run(bc.health()) is False


def test_close_page_closes_page_and_isolated_context(monkeypatch):
    class FakeContext:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    class FakePage:
        def __init__(self):
            self.context = FakeContext()
            self.closed = False

        async def close(self):
            self.closed = True

    page = FakePage()
    monkeypatch.setattr(bc, "ISOLATE_CONTEXTS", True)
    asyncio.run(bc._close_page(page))
    assert page.closed is True
    assert page.context.closed is True


def test_close_page_keeps_shared_context(monkeypatch):
    """With isolation off, the page closes but the shared context survives."""

    class FakeContext:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    class FakePage:
        def __init__(self):
            self.context = FakeContext()
            self.closed = False

        async def close(self):
            self.closed = True

    page = FakePage()
    monkeypatch.setattr(bc, "ISOLATE_CONTEXTS", False)
    asyncio.run(bc._close_page(page))
    assert page.closed is True
    assert page.context.closed is False


# ---------------------------------------------------------------------------
#  Named sessions (login persistence)
# ---------------------------------------------------------------------------

class _FakeSessionContext:
    """Context double that records pages and participates in session bookkeeping."""

    def __init__(self, recorder):
        self._recorder = recorder
        self.closed = False
        self.cookies = []

    async def add_cookies(self, cookies):
        self.cookies.extend(cookies)

    def is_closed(self):
        return self.closed

    async def new_page(self):
        self._recorder["pages"] = self._recorder.get("pages", 0) + 1

        class _FakePage:
            def __init__(self, context):
                self.context = context
                self.routes = []
                self.closed = False

            async def route(self, pattern, handler):
                self.routes.append(pattern)

            async def close(self):
                self.closed = True

        return _FakePage(self)

    async def close(self):
        self.closed = True


def _session_fake_browser(recorder):
    class _FakeBrowserWithSessions:
        def __init__(self):
            self.connected = True
            self.contexts = []

        def is_connected(self):
            return self.connected

        async def new_context(self, **kwargs):
            recorder["contexts"] = recorder.get("contexts", 0) + 1
            recorder.setdefault("context_kwargs", []).append(kwargs)
            return _FakeSessionContext(recorder)

    return _FakeBrowserWithSessions()


@pytest.fixture
def session_playwright(fake_playwright, monkeypatch):
    """Replace the fake factory so connects return a session-capable browser."""
    recorder = fake_playwright

    browser = _session_fake_browser(recorder)

    class _FakePlaywright:
        firefox = type("F", (), {})()

        async def start(self):
            return self

        async def stop(self):
            pass

    async def _connect(ws_url, **kwargs):
        recorder["connect"] = ws_url
        return browser

    _FakePlaywright.firefox.connect = staticmethod(_connect)
    import bridge.browser_client as bcl

    monkeypatch.setattr(bcl, "async_playwright", lambda: _FakePlaywright())
    return recorder


def test_get_session_creates_once(session_playwright):
    a1 = asyncio.run(bc.get_session("work"))
    a2 = asyncio.run(bc.get_session("work"))
    b = asyncio.run(bc.get_session("other"))
    assert session_playwright["contexts"] == 2  # one per distinct name, not per call
    assert a1 is a2 and a1 is not b
    assert bc.list_sessions() == ["other", "work"]


def test_session_limit_rejects_excess(session_playwright, monkeypatch):
    monkeypatch.setattr(bc, "MAX_SESSIONS", 1)
    asyncio.run(bc.get_session("a"))
    with pytest.raises(bc.SessionLimitError, match="Session limit reached"):
        asyncio.run(bc.get_session("b"))
    assert asyncio.run(bc.close_session("a")) is True  # freeing makes room
    asyncio.run(bc.get_session("b"))


def test_set_session_cookies_imports_into_existing_session(session_playwright):
    ctx = asyncio.run(bc.get_session("work"))
    cookie = {"name": "sid", "value": "x", "url": "https://example.com"}
    assert asyncio.run(bc.set_session_cookies("work", [cookie])) is True
    assert ctx.cookies == [cookie]
    assert asyncio.run(bc.set_session_cookies("missing", [cookie])) is False


def test_new_page_does_not_reuse_a_named_session_context(monkeypatch, session_playwright):
    """With isolation off, sessionless pages get their own shared context."""
    monkeypatch.setattr(bc, "ISOLATE_CONTEXTS", False)
    session_ctx = asyncio.run(bc.get_session("login"))
    page = asyncio.run(bc._new_page())
    assert page.context is not session_ctx
    page2 = asyncio.run(bc._new_page())
    assert page2.context is page.context
    assert session_playwright["contexts"] == 2  # session + dedicated shared context


def test_close_session_closes_context(session_playwright):
    ctx = asyncio.run(bc.get_session("work"))
    assert asyncio.run(bc.close_session("work")) is True
    assert ctx.closed is True
    assert bc.list_sessions() == []
    assert asyncio.run(bc.close_session("work")) is False  # already gone


def test_close_page_keeps_session_context(session_playwright):
    """Pages served from a named session must not close that context."""
    ctx = asyncio.run(bc.get_session("work"))
    page = asyncio.run(ctx.new_page())
    asyncio.run(bc._close_page(page))
    assert page.closed is True
    assert ctx.closed is False  # the session survives the request
    assert bc.list_sessions() == ["work"]


def test_new_page_uses_session_context_and_guard(session_playwright):
    asyncio.run(bc._new_page("work"))
    assert session_playwright["contexts"] == 1
    asyncio.run(bc._new_page("work"))
    assert session_playwright["contexts"] == 1  # second request reuses the session



def test_context_timezone_derived_from_proxy(session_playwright, monkeypatch):
    """With a proxy configured, the egress timezone (resolved once through the
    proxy) is applied to every new context."""
    monkeypatch.setattr(bc, "CAMOUFOX_PROXY_SERVER", "http://10.8.8.1:8088")
    monkeypatch.setattr(bc, "CAMOUFOX_TIMEZONE", "")
    monkeypatch.setattr(bc, "_resolve_timezone_sync", lambda: "Asia/Hong_Kong")

    asyncio.run(bc._new_page("work"))
    asyncio.run(bc._new_page())
    kwargs = session_playwright["context_kwargs"]
    assert kwargs[0] == {"timezone_id": "Asia/Hong_Kong"}
    assert kwargs[1] == {"timezone_id": "Asia/Hong_Kong"}
    # resolved once, cached globally
    assert session_playwright["contexts"] == 2


def test_context_timezone_retries_after_lookup_failure(session_playwright, monkeypatch):
    """A transient ip-api.com failure must not cache the browser default
    timezone for the rest of the process lifetime."""
    monkeypatch.setattr(bc, "CAMOUFOX_PROXY_SERVER", "http://10.8.8.1:8088")
    monkeypatch.setattr(bc, "CAMOUFOX_TIMEZONE", "")
    monkeypatch.setattr(bc, "_timezone_id", None)
    monkeypatch.setattr(bc, "_timezone_resolved", False)
    calls = {"n": 0}

    def flaky_resolve():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("lookup failed")
        return "Asia/Hong_Kong"

    monkeypatch.setattr(bc, "_resolve_timezone_sync", flaky_resolve)
    assert asyncio.run(bc._context_timezone()) is None
    assert asyncio.run(bc._context_timezone()) == "Asia/Hong_Kong"
    assert calls["n"] == 2


def test_context_timezone_override_wins(session_playwright, monkeypatch):
    monkeypatch.setattr(bc, "CAMOUFOX_PROXY_SERVER", "http://10.8.8.1:8088")
    monkeypatch.setattr(bc, "CAMOUFOX_TIMEZONE", "Asia/Tokyo")
    called = {"n": 0}

    def fake_resolve():
        called["n"] += 1
        return "Asia/Hong_Kong"

    monkeypatch.setattr(bc, "_resolve_timezone_sync", fake_resolve)
    asyncio.run(bc._new_page())
    assert session_playwright["context_kwargs"][-1] == {"timezone_id": "Asia/Tokyo"}
    assert called["n"] == 0  # explicit override: no lookup at all


def test_context_timezone_skipped_without_proxy(session_playwright, monkeypatch):
    monkeypatch.setattr(bc, "CAMOUFOX_PROXY_SERVER", "")
    monkeypatch.setattr(bc, "CAMOUFOX_TIMEZONE", "")
    asyncio.run(bc._new_page())
    assert session_playwright["context_kwargs"][-1] == {}


# ---------------------------------------------------------------------------
#  SERP circuit breaker (per-engine empty-results skip)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_serp_breaker():
    bc._serp_breaker.clear()
    yield
    bc._serp_breaker.clear()


def test_serp_breaker_opens_after_threshold():
    bc._serp_breaker_record("google", False)
    assert not bc._serp_breaker_skip("google")  # one failure: still tried
    bc._serp_breaker_record("google", False)
    assert bc._serp_breaker_skip("google")  # threshold reached: skipped


def test_serp_breaker_resets_on_success():
    bc._serp_breaker_record("google", False)
    bc._serp_breaker_record("google", False)
    bc._serp_breaker_record("google", True)
    assert not bc._serp_breaker_skip("google")


def test_serp_breaker_cooldown_expires(monkeypatch):
    bc._serp_breaker_record("google", False)
    bc._serp_breaker_record("google", False)
    assert bc._serp_breaker_skip("google")
    # Cooldowns use time.monotonic(); fake the clock past the expiry.
    real_monotonic = bc.time.monotonic
    monkeypatch.setattr(bc.time, "monotonic", lambda: real_monotonic() + bc.SERP_BREAKER_COOLDOWN + 1)
    assert not bc._serp_breaker_skip("google")


def test_serp_breaker_tracks_engines_independently():
    bc._serp_breaker_record("google", False)
    bc._serp_breaker_record("google", False)
    assert bc._serp_breaker_skip("google")
    assert not bc._serp_breaker_skip("duckduckgo")


def test_search_web_skips_unknown_engine_and_tries_the_rest(monkeypatch):
    """An unknown engine name (typo in BROWSER_SEARCH_ENGINES) must skip only
    that entry — the remaining engines still serve the query."""
    _mock_serp_pages(
        monkeypatch, google=[], ddg=[{"title": "t", "url": "https://example.com", "snippet": "s"}], ddg_lite=[],
    )
    out = asyncio.run(bc.search_web("q", engines=("ask jeeves", "duckduckgo")))
    assert out["engine"] == "duckduckgo"
    assert out["results"] == [{"title": "t", "url": "https://example.com/", "snippet": "s"}]


def test_search_web_all_unknown_engines_degrades_empty():
    """With every engine name unknown, the search degrades to an empty result
    instead of raising — the caller keeps its fallback chain semantics."""
    out = asyncio.run(bc.search_web("q", engines=("ask jeeves",)))
    assert out["results"] == []
    assert out["engines_tried"] == []


def _mock_serp_pages(monkeypatch, *, google, ddg, ddg_lite):
    """Make search_web runnable offline: fake parsers and page plumbing."""
    seen = {}

    async def parser(name, page, query, count, **kwargs):
        seen[name] = kwargs.get("time_range")
        return {"google": google, "duckduckgo": ddg, "duckduckgo lite": ddg_lite}[name]

    async def fake_new_page():
        return object()

    async def fake_close(page):
        pass

    monkeypatch.setattr(bc, "_serp_google", lambda *a, **k: parser("google", *a, **k))
    monkeypatch.setattr(bc, "_serp_ddg", lambda *a, **k: parser("duckduckgo", *a, **k))
    monkeypatch.setattr(bc, "_serp_ddg_lite", lambda *a, **k: parser("duckduckgo lite", *a, **k))
    monkeypatch.setattr(bc, "_new_page", fake_new_page)
    monkeypatch.setattr(bc, "_close_page", fake_close)
    return seen


def test_search_web_ddg_serves_time_filtered_queries(monkeypatch):
    """A challenged google no longer empties day/week/month searches: the DDG
    HTML engine honors its `df` date filter, so it stays eligible."""
    seen = _mock_serp_pages(
        monkeypatch, google=[], ddg=[{"title": "t", "url": "https://example.com", "snippet": "s"}], ddg_lite=[],
    )
    result = asyncio.run(bc.search_web("q", engines=("google", "duckduckgo"), time_range="day"))
    assert result["engine"] == "duckduckgo"
    assert result["results"]
    assert seen["duckduckgo"] == "day"


def test_search_web_keeps_lite_off_time_filtered_queries(monkeypatch):
    """Lite ignores the `df` date parameter — it must not serve day/week/month
    queries with unfiltered results."""
    _mock_serp_pages(monkeypatch, google=[], ddg=[], ddg_lite=[{"title": "t", "url": "https://example.com", "snippet": "s"}])
    result = asyncio.run(bc.search_web("q", engines=("google", "duckduckgo lite"), time_range="week"))
    assert result["results"] == []
    assert result["engines_tried"] == ["google"]


def test_search_web_year_stays_google_only(monkeypatch):
    """DDG's date filter has no 'year' option — year queries never fall back
    to DDG with a silently different range."""
    _mock_serp_pages(monkeypatch, google=[], ddg=[{"title": "t", "url": "https://example.com", "snippet": "s"}], ddg_lite=[])
    result = asyncio.run(bc.search_web("q", engines=("google", "duckduckgo"), time_range="year"))
    assert result["results"] == []
    assert result["engines_tried"] == ["google"]


def test_search_web_non_english_stays_google_only(monkeypatch):
    """Language filters keep DDG ineligible (it cannot enforce `lr`)."""
    _mock_serp_pages(monkeypatch, google=[], ddg=[{"title": "t", "url": "https://example.com", "snippet": "s"}], ddg_lite=[])
    result = asyncio.run(bc.search_web("q", engines=("google", "duckduckgo"), language="de"))
    assert result["results"] == []
    assert result["engines_tried"] == ["google"]


def test_serp_ddg_maps_time_range_to_df_param(monkeypatch):
    class FakePage:
        def __init__(self):
            self.urls = []

        async def goto(self, url, **kwargs):
            self.urls.append(url)

        async def wait_for_timeout(self, ms):
            pass

        async def content(self):
            return "<html></html>"

    page = FakePage()
    monkeypatch.setattr(bc, "parse_serp", lambda html, engine, count: [])
    asyncio.run(bc._serp_ddg(page, "nasdaq futures", 10, time_range="day"))
    assert page.urls[0].endswith("&df=d")
    asyncio.run(bc._serp_ddg(page, "nasdaq futures", 10))
    assert "df=" not in page.urls[1]
