"""Unit tests for the /search stage chain (no network required).

Chain under test (SEARCH_PRIMARY): SearXNG merge → SearXNG "!bing" forced
query → stealth-browser SERPs, or browser-first when SEARCH_PRIMARY=browser.
All clients are faked; the tests assert wiring and gating, not network
behavior.
"""

import asyncio
import logging

import bridge.main as main_mod
import httpx
import pytest


@pytest.fixture(autouse=True)
def _pin_classic_chain(monkeypatch):
    """Pin the classic searxng-primary chain: module-level knobs are read at
    import time and defaults changed over time — tests must not depend on
    deployment config. Individual tests override via monkeypatch."""
    monkeypatch.setattr(main_mod, "SEARCH_PRIMARY", "searxng")
    monkeypatch.setattr(main_mod, "SEARXNG_ENABLED", True)
    monkeypatch.setattr(main_mod, "SEARCH_FALLBACK_BING", True)
    monkeypatch.setattr(main_mod, "SEARCH_FALLBACK_BROWSER", True)
    # Keep the optional cloud fallbacks (Jina/Exa) out of these tests
    # regardless of the deployment .env — with EXA_ENABLED=true in a deployed
    # stack, an all-stages-empty test would otherwise hit the real API.
    monkeypatch.setattr(main_mod, "JINA_SEARCH_FALLBACK", False)
    monkeypatch.setattr(main_mod, "JINA_SCRAPE_FALLBACK", False)
    monkeypatch.setattr(main_mod, "EXA_SEARCH_FALLBACK", False)
    monkeypatch.setattr(main_mod, "EXA_SCRAPE_FALLBACK", False)


def _hit(title: str = "Example") -> dict:
    return {"title": title, "url": "https://example.com/", "content": "example snippet", "engine": "x"}


def _searxng_response(results: list[dict], unresponsive: list | None = None) -> dict:
    return {
        "query": "q",
        "number_of_results": len(results),
        "results": results,
        "unresponsive_engines": unresponsive or [],
    }


def _run(q: str = "q", **kwargs) -> dict:
    defaults = {"categories": None, "language": "en", "pageno": 1, "time_range": None, "safesearch": 0, "max_results": 10}
    defaults.update(kwargs)
    return asyncio.run(main_mod._search_with_fallbacks(q, **defaults))


def _boom(*_a, **_k):
    raise RuntimeError("connection refused")


def test_concurrent_search_timings_follow_request_ids(monkeypatch, caplog):
    async def search(query, **kwargs):
        await asyncio.sleep(0)
        return _searxng_response([_hit()] if query == "first" else [])

    monkeypatch.setattr(main_mod, "searxng_search", search)
    monkeypatch.setattr(main_mod, "SEARCH_FALLBACK_BING", False)
    monkeypatch.setattr(main_mod, "SEARCH_FALLBACK_BROWSER", False)

    async def run():
        transport = httpx.ASGITransport(app=main_mod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await asyncio.gather(
                client.get("/search?q=first", headers={"X-Request-ID": "one"}),
                client.get("/search?q=second", headers={"X-Request-ID": "two"}),
            )

    with caplog.at_level(logging.INFO, logger=main_mod.__name__):
        responses = asyncio.run(run())
    assert [r.headers["x-request-id"] for r in responses] == ["one", "two"]
    timings = [m for m in caplog.messages if m.startswith("operation=search")]
    assert len(timings) == 2
    assert any("status=ok" in m and "req=one" in m for m in timings)
    assert any("status=empty" in m and "req=two" in m for m in timings)


def test_empty_cloud_search_survives_later_provider_failure(monkeypatch, caplog):
    monkeypatch.setattr(main_mod, "SEARXNG_ENABLED", False)
    monkeypatch.setattr(main_mod, "SEARCH_FALLBACK_BROWSER", False)
    monkeypatch.setattr(main_mod, "TINYFISH_SEARCH_FALLBACK", True)
    monkeypatch.setattr(main_mod, "JINA_SEARCH_FALLBACK", True)

    async def empty(query, **kwargs):
        return {"query": query, "results": [], "number_of_results": 0}

    monkeypatch.setattr(main_mod, "tinyfish_search", empty)
    monkeypatch.setattr(main_mod, "jina_search", _boom)
    with caplog.at_level(logging.INFO, logger=main_mod.__name__):
        result = _run("private query")
    assert result["results"] == []
    assert result["provider"] == "tinyfish"
    assert [(a["provider"], a["status"]) for a in result["attempts"]] == [("tinyfish", "empty"), ("jina", "unavailable")]
    assert "operation=search provider=tinyfish status=empty seconds=" in caplog.text
    assert "private query" not in caplog.text


# ---------------------------------------------------------------------------
#  Stage 0 — primary SearXNG merge succeeds
# ---------------------------------------------------------------------------

def test_primary_results_skip_fallbacks(monkeypatch):
    """A non-empty primary response must be returned untouched, no fallback calls."""
    calls: list[str] = []

    async def fake_searxng(query, **_k):
        calls.append(f"searxng:{query}")
        return _searxng_response([_hit()])

    def fail(*_a, **_k):
        raise AssertionError("fallback must not run when the primary merge returns results")

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fail)
    resp = _run()
    assert calls == ["searxng:q"]
    assert "fallback" not in resp
    assert resp["results"][0]["engine"] == "x"


# ---------------------------------------------------------------------------
#  Stage 1 — bing fallback via SearXNG bang
# ---------------------------------------------------------------------------

def test_bing_fallback_when_merge_empty(monkeypatch):
    seen: list[str] = []

    async def fake_searxng(query, **_k):
        seen.append(query)
        if query.startswith("!bing"):
            return _searxng_response([_hit("Bing result")])
        return _searxng_response([], unresponsive=[["duckduckgo", "CAPTCHA"]])

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    resp = _run()
    assert seen == ["q", "!bing q"]
    assert resp["fallback"] == "bing"
    # The bang must not leak into the query the client sees.
    assert resp["query"] == "q"
    # Primary's unresponsive list is preserved so clients still see the gap.
    assert resp["unresponsive_engines"] == [["duckduckgo", "CAPTCHA"]]


def test_bing_error_falls_through_to_browser(monkeypatch):
    async def fake_searxng(query, **_k):
        if query.startswith("!bing"):
            raise RuntimeError("searxng exploded")
        return _searxng_response([])

    async def fake_browser(query, count=10, engines=("duckduckgo",)):
        assert engines == main_mod.BROWSER_SEARCH_ENGINES
        return {"engine": "google", "results": [{"title": "G", "url": "https://g.example/", "snippet": "s"}]}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["fallback"] == "browser:google"


# ---------------------------------------------------------------------------
#  Stage 2 — stealth-browser SERP fallback
# ---------------------------------------------------------------------------

def test_browser_fallback_normalizes_results(monkeypatch):
    async def fake_searxng(query, **_k):
        return _searxng_response([])

    async def fake_browser(query, count=10, engines=None):
        return {
            "engine": "google",
            "results": [
                {"title": "G1", "url": "https://a.example/", "snippet": " alpha "},
                {"title": "no url"},  # dropped — no url
            ],
        }

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["fallback"] == "browser:google"
    assert resp["number_of_results"] == 1
    assert resp["results"] == [{"title": "G1", "url": "https://a.example/", "content": "alpha", "engine": "google"}]


def test_browser_falls_back_to_ddg_when_google_empty(monkeypatch):
    async def fake_searxng(query, **_k):
        return _searxng_response([])

    async def fake_browser(query, count=10, engines=None):
        assert list(engines) == list(main_mod.BROWSER_SEARCH_ENGINES)
        return {"engine": "duckduckgo", "results": [{"title": "D", "url": "https://d.example/", "snippet": "s"}]}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["fallback"] == "browser:duckduckgo"


def test_everything_empty_returns_primary(monkeypatch):
    async def fake_searxng(query, **_k):
        return _searxng_response([])

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "duckduckgo", "results": [], "engines_tried": list(engines)}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["results"] == []
    assert "fallback" not in resp


def test_searxng_down_browser_serves(monkeypatch):
    """SearXNG container down entirely → the browser fallback still answers."""

    async def fake_searxng(query, **_k):
        _boom()

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "duckduckgo", "results": [{"title": "D", "url": "https://d.example/", "snippet": "s"}]}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["fallback"] == "browser:duckduckgo"
    assert resp["results"][0]["url"] == "https://d.example/"


def test_searxng_down_and_browser_empty_serves_empty_result(monkeypatch):
    """A healthy-but-empty browser SERP is a response, not a failure: SearXNG
    being down must not turn a legitimate zero-hit query into a 502."""

    async def fake_searxng(query, **_k):
        _boom()

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "duckduckgo", "results": []}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["results"] == []
    assert resp["number_of_results"] == 0
    assert resp["provider"] == "browser"


# ---------------------------------------------------------------------------
#  Gating
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"categories": "images"},
    {"categories": "it,news"},
    {"pageno": 2},
])
def test_non_general_or_paged_queries_never_fall_back(monkeypatch, kwargs):
    async def fake_searxng(query, **_k):
        return _searxng_response([])

    def fail(*_a, **_k):
        raise AssertionError("fallback must be gated to general first-page searches")

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fail)
    resp = _run(**kwargs)
    assert resp["results"] == []
    assert "fallback" not in resp


def test_general_category_still_falls_back(monkeypatch):
    async def fake_searxng(query, **_k):
        return _searxng_response([])

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "google", "results": [{"title": "G", "url": "https://g.example/", "snippet": "s"}]}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run(categories="general")
    assert resp["fallback"] == "browser:google"


def test_explicit_bang_query_never_falls_back(monkeypatch):
    async def fake_searxng(query, **_k):
        return _searxng_response([])

    def fail(*_a, **_k):
        raise AssertionError("an explicit !bang means the caller directs engines — no fallback")

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fail)
    resp = _run(q="!google rust")
    assert resp["results"] == []


# ---------------------------------------------------------------------------
#  Env knobs
# ---------------------------------------------------------------------------

def test_bing_knob_off_skips_bing(monkeypatch):
    monkeypatch.setattr(main_mod, "SEARCH_FALLBACK_BING", False)

    async def fake_searxng(query, **_k):
        if query.startswith("!bing"):
            raise AssertionError("bing stage must be skipped when SEARCH_FALLBACK_BING is off")
        return _searxng_response([])

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "google", "results": [{"title": "G", "url": "https://g.example/", "snippet": "s"}]}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["fallback"] == "browser:google"


def test_browser_knob_off_skips_browser(monkeypatch):
    monkeypatch.setattr(main_mod, "SEARCH_FALLBACK_BROWSER", False)

    async def fake_searxng(query, **_k):
        return _searxng_response([])

    def fail(*_a, **_k):
        raise AssertionError("browser stage must be skipped when SEARCH_FALLBACK_BROWSER is off")

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fail)
    resp = _run()
    assert resp["results"] == []
    assert "fallback" not in resp


# ---------------------------------------------------------------------------
#  SEARCH_PRIMARY=browser — browser SERPs first, SearXNG as fallback
# ---------------------------------------------------------------------------

def test_browser_primary_serves_without_searxng(monkeypatch):
    """In browser-primary mode a working browser stage must not touch SearXNG."""
    monkeypatch.setattr(main_mod, "SEARCH_PRIMARY", "browser")

    def fail(*_a, **_k):
        raise AssertionError("searxng stage must not run when the browser stage serves")

    async def fake_browser(query, count=10, engines=None):
        assert list(engines) == list(main_mod.BROWSER_SEARCH_ENGINES)
        return {"engine": "duckduckgo", "results": [{"title": "D", "url": "https://d.example/", "snippet": "s"}]}

    monkeypatch.setattr(main_mod, "searxng_search", fail)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert "fallback" not in resp
    assert resp["provider"] == "browser:duckduckgo"
    assert resp["fallback_used"] is False
    assert [(a["provider"], a["status"]) for a in resp["attempts"]] == [("browser", "ok")]


def test_browser_primary_falls_back_to_searxng(monkeypatch):
    monkeypatch.setattr(main_mod, "SEARCH_PRIMARY", "browser")
    seen: list[str] = []

    async def fake_searxng(query, **_k):
        seen.append(query)
        return _searxng_response([_hit("SearXNG result")])

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "duckduckgo", "results": []}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert seen == ["q"]
    assert resp["fallback"] == "searxng"
    assert resp["results"][0]["engine"] == "x"


def test_browser_primary_searxng_down_serves_empty(monkeypatch):
    """Browser-primary + browser empty + SearXNG unreachable: the browser
    response is served as an empty result set (200), not misreported as a
    total infrastructure failure."""
    monkeypatch.setattr(main_mod, "SEARCH_PRIMARY", "browser")

    async def fake_searxng(query, **_k):
        _boom()

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "duckduckgo", "results": []}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["results"] == []
    assert resp["provider"] == "browser"


def test_browser_primary_bing_stage_absent(monkeypatch):
    """Bing is dropped from the chain — it must never be consulted, even as
    a stage between browser and searxng in browser-primary mode."""
    monkeypatch.setattr(main_mod, "SEARCH_PRIMARY", "browser")

    async def fake_searxng(query, **_k):
        assert not query.startswith("!bing"), "bing stage must not exist anymore"
        return _searxng_response([])

    async def fake_browser(query, count=10, engines=None):
        return {"engine": "duckduckgo", "results": []}

    monkeypatch.setattr(main_mod, "searxng_search", fake_searxng)
    monkeypatch.setattr(main_mod, "browser_web_search", fake_browser)
    resp = _run()
    assert resp["results"] == []


def test_browser_filters_are_forwarded_and_cloud_stages_skipped(monkeypatch):
    monkeypatch.setattr(main_mod, "SEARCH_PRIMARY", "browser")
    monkeypatch.setattr(main_mod, "JINA_SEARCH_FALLBACK", True)
    monkeypatch.setattr(main_mod, "EXA_SEARCH_FALLBACK", True)
    seen = {}

    async def browser(query, **kwargs):
        seen.update(kwargs)
        return {"results": []}

    async def searxng(query, **kwargs):
        return _searxng_response([])

    def fail(*args, **kwargs):
        raise AssertionError("cloud providers cannot enforce these filters")

    monkeypatch.setattr(main_mod, "browser_web_search", browser)
    monkeypatch.setattr(main_mod, "searxng_search", searxng)
    monkeypatch.setattr(main_mod, "jina_search", fail)
    monkeypatch.setattr(main_mod, "exa_search", fail)
    out = _run(language="fr", time_range="week", safesearch=2)
    assert (seen["language"], seen["time_range"], seen["safesearch"]) == ("fr", "week", 2)
    assert out["filters_applied"]["time_range"] == "week"
    assert [a["provider"] for a in out["attempts"] if a.get("reason") == "unsupported filters"] == ["jina", "exa"]
