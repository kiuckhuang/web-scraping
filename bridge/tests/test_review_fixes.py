"""Regression tests for the code-review hardening batch."""
from __future__ import annotations

import asyncio
import time

import pytest
from bridge.exa_client import ExaError
from bridge.http_client import Escalation, _build_result, _fetch_public_sync
from bridge.logging_utils import redact
from bridge.retry import parse_retry_after
from fastapi import HTTPException

from bridge import browser_client, ceramic_client, egress_guard, exa_client, jina_client, main, ssrf, tinyfish_client


def test_malformed_url_is_400_not_500():
    with pytest.raises(HTTPException) as excinfo:
        main._validate_public_url("http://[::1")
    assert excinfo.value.status_code == 400
    assert main._is_public_url("http://[::1") is False


def test_nat64_embedded_loopback_is_blocked():
    assert ssrf.is_public_http_url("http://[64:ff9b::7f00:1]/") is False
    assert ssrf.is_public_http_url("http://[64:ff9b::a9fe:a9fe]/") is False
    with pytest.raises(ssrf.UrlBlockedError):
        ssrf.resolve_public_addresses("64:ff9b::7f00:1", 80)


def test_trailing_bang_disables_fallback_stages():
    assert main._fallback_allowed(None, 1, "laptop !ddg") is False
    assert main._fallback_allowed(None, 1, "laptop") is True


def test_remaining_budget_tracks_request_deadline():
    token = main._request_deadline.set(time.monotonic() + 5)
    try:
        assert 0 < main._remaining(75) <= 5
    finally:
        main._request_deadline.reset(token)
    assert main._remaining(75) == 75


@pytest.mark.parametrize("status, body", [(204, ""), (304, ""), (404, "gone"), (200, "   ")])
def test_http_fastpath_escalates_non_200_or_empty(monkeypatch, status, body):
    monkeypatch.setattr("bridge.http_client._request_raw", lambda url: (status, url, {}, body))
    monkeypatch.setattr("bridge.http_client.ssrf.validate_public_url", lambda url: url)
    with pytest.raises(Escalation):
        _fetch_public_sync("https://example.com/", mode="extract")


def test_http_fastpath_fetch_keeps_nav_and_drops_scripts():
    html = "<html><head><title>T</title><script>var x=1</script></head><body><nav>menu</nav><p>body</p><footer>foot</footer></body></html>"
    result = _build_result("https://example.com/", html, "fetch", 200)
    assert "menu" in result["text"] and "foot" in result["text"]
    assert "var x" not in result["text"]


def test_http_fastpath_tables_include_footer_tables():
    html = "<html><body><footer><table><tr><td>footer-cell</td></tr></table></footer></body></html>"
    result = _build_result("https://example.com/", html, "extract", 200)
    assert any("footer-cell" in cell for table in result["tables"] for row in table["rows"] for cell in row)


def test_redaction_covers_prefixed_secret_names_and_encoding():
    cases = {
        "https://x/?access_token=SECRET": "SECRET",
        "https://x/?api-key=KEY2": "KEY2",
        "https://x/?X-Amz-Signature=AWS": "AWS",
        "https%3A%2F%2Fuser:pass%40host%3FX-Amz-Signature%3DAWS": "AWS",
    }
    for raw, secret in cases.items():
        masked = redact(raw)
        assert secret not in masked
        assert "***" in masked


def test_parse_retry_after_accepts_seconds_and_http_date():
    assert parse_retry_after("12") == 12.0
    assert parse_retry_after("2.5") == 2.5
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") is not None
    assert parse_retry_after("not-a-date") is None
    assert parse_retry_after(None) is None
    assert parse_retry_after("-3") is None


def test_exa_scrape_without_key_refuses_to_call_out(monkeypatch):
    monkeypatch.setattr(exa_client, "EXA_ENABLED", True)
    monkeypatch.setattr(exa_client, "EXA_API_KEY", "")
    with pytest.raises(ExaError) as excinfo:
        asyncio.run(exa_client.scrape("https://example.com/"))
    assert excinfo.value.bridge_status == 503


def test_operation_deadline_treats_tinyfish_search_as_search(monkeypatch):
    async def slow(_scope, _receive, _send):
        await asyncio.sleep(10)

    monkeypatch.setattr(main, "SEARCH_MAX_SECONDS", 0.05)
    monkeypatch.setattr(main, "SCRAPE_MAX_SECONDS", 5)
    messages = []

    async def send(message):
        messages.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    asyncio.run(main.OperationDeadline(slow)({"type": "http", "path": "/tinyfish_search"}, receive, send))
    assert messages[0]["status"] == 504


def test_search_and_scrape_bad_result_url_is_isolated(monkeypatch):
    """One malformed result URL must not abort the whole combined request."""

    async def fake_search(*_a, **_k):
        return {"results": [{"title": "bad", "url": "http://[::1"}]}

    monkeypatch.setattr(main, "_search_with_fallbacks", fake_search)
    req = main.SearchAndScrapeRequest(query="q", max_results=1)
    resp = asyncio.run(main.search_and_scrape(req))
    assert resp["results"][0]["content"] is None
    assert "scrape_error" in resp["results"][0]


def test_http_fastpath_detects_cloudflare_challenge_iframe():
    html = (
        "<html><head><title>Verify</title></head>"
        '<body><iframe src="https://challenges.cloudflare.com/turnstile/v0"></iframe>'
        "<p>" + ("word " * 100) + "</p></body></html>"
    )
    with pytest.raises(Escalation, match="WAF challenge"):
        _build_result("https://example.com/", html, "extract", 200)


def test_http_fastpath_follows_mixed_case_location_header(monkeypatch):
    calls: list[str] = []

    def fake_raw(url: str):
        calls.append(url)
        if len(calls) == 1:
            return 302, url, {"Location": "https://example.com/final"}, ""
        return 200, url, {}, "<html><body><main><p>" + ("hello " * 60) + "</p></main></body></html>"

    monkeypatch.setattr("bridge.http_client._request_raw", fake_raw)
    monkeypatch.setattr("bridge.http_client.ssrf.validate_public_url", lambda url: url)
    result = _fetch_public_sync("https://example.com/start", mode="extract")
    assert calls == ["https://example.com/start", "https://example.com/final"]
    assert result["url"] == "https://example.com/final"


def test_browser_proxy_url_encodes_credentials_and_strips_existing_userinfo(monkeypatch):
    monkeypatch.setattr(browser_client, "CAMOUFOX_PROXY_SERVER", "http://old:creds@proxy.example:8080")
    monkeypatch.setattr(browser_client, "CAMOUFOX_PROXY_USERNAME", "user@domain")
    monkeypatch.setattr(browser_client, "CAMOUFOX_PROXY_PASSWORD", "p:a/s#s%1")
    url = browser_client._proxy_url()
    assert url == "http://user%40domain:p%3Aa%2Fs%23s%251@proxy.example:8080"


def test_browser_create_session_applies_timezone_and_is_atomic(monkeypatch):
    created_kwargs: list[dict] = []

    class FakeBrowser:
        def is_connected(self):
            return True

        async def new_context(self, **kwargs):
            await asyncio.sleep(0.01)
            created_kwargs.append(kwargs)
            return object()

    async def fake_get_browser():
        return FakeBrowser()

    async def fake_tz():
        return "America/New_York"

    monkeypatch.setattr(browser_client, "_sessions", {})
    monkeypatch.setattr(browser_client, "_get_browser", fake_get_browser)
    monkeypatch.setattr(browser_client, "_context_timezone", fake_tz)

    async def go():
        return await asyncio.gather(
            browser_client.create_session("login"),
            browser_client.create_session("login"),
        )

    outcomes = asyncio.run(go())
    assert sorted(outcomes) == [False, True]
    assert created_kwargs == [{"timezone_id": "America/New_York"}]


def test_close_page_swallows_close_errors(monkeypatch):
    monkeypatch.setattr(browser_client, "ISOLATE_CONTEXTS", True)
    monkeypatch.setattr(browser_client, "_sessions", {})

    class DeadContext:
        async def close(self):
            raise RuntimeError("context already closed")

    class DeadPage:
        context = DeadContext()

        async def close(self):
            raise RuntimeError("target crashed")

    asyncio.run(browser_client._close_page(DeadPage()))


def test_egress_guard_host_header_omits_default_port_80():
    assert egress_guard._host_header("example.com", 80) == "example.com"
    assert egress_guard._host_header("example.com", 8080) == "example.com:8080"
    assert egress_guard._host_header("2001:db8::1", 80) == "[2001:db8::1]"
    assert egress_guard._host_header("2001:db8::1", 8080) == "[2001:db8::1]:8080"


def test_empty_browser_serp_records_empty_attempt_status(monkeypatch):
    monkeypatch.setattr(main, "SEARXNG_ENABLED", False)
    monkeypatch.setattr(main, "SEARCH_FALLBACK_BROWSER", True)
    monkeypatch.setattr(main, "TINYFISH_SEARCH_FALLBACK", False)
    monkeypatch.setattr(main, "JINA_SEARCH_FALLBACK", False)
    monkeypatch.setattr(main, "EXA_SEARCH_FALLBACK", False)
    monkeypatch.setattr(main, "CERAMIC_SEARCH_FALLBACK", False)
    monkeypatch.setattr(main, "_search_cache", {})

    async def empty_browser(*_a, **_k):
        return {"engine": "duckduckgo", "results": []}

    monkeypatch.setattr(main, "browser_web_search", empty_browser)
    resp = asyncio.run(
        main._search_with_fallbacks(
            "nothing", categories=None, language="en", pageno=1, time_range=None, safesearch=0, max_results=5,
        )
    )
    assert resp["results"] == []
    assert [(a["provider"], a["status"]) for a in resp["attempts"]] == [("browser", "empty")]


def test_cache_set_isolates_caller_mutations(monkeypatch):
    monkeypatch.setattr(main, "_cache", {})
    monkeypatch.setattr(main, "_cache_bytes", 0)
    payload = {"url": "https://example.com/", "tables": [{"rows": [["a"]]}]}
    main._cache_set("https://example.com/", "extract", payload)
    payload["tables"].append({"rows": [["mutated"]]})
    cached = asyncio.run(main._cache_get("https://example.com/", "extract"))
    assert cached is not None
    assert cached["tables"] == [{"rows": [["a"]]}]


def test_tinyfish_error_handles_string_error_and_mixed_case_retry_after():
    with pytest.raises(tinyfish_client.TinyFishError) as excinfo:
        tinyfish_client._raise_for_error(429, {"error": "slow down"}, {"Retry-After": "45"})
    assert excinfo.value.bridge_status == 429
    assert excinfo.value.retry_after == 45.0
    assert "slow down" in str(excinfo.value)


def test_cloud_clients_handle_non_dict_json_responses(monkeypatch):
    class FakeResp:
        status_code = 502
        text = "null"
        headers: dict[str, str] = {}

        def json(self):
            return None

    class FakeClient:
        async def request(self, *_a, **_k):
            return FakeResp()

    monkeypatch.setattr(jina_client, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(exa_client, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(ceramic_client, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(tinyfish_client, "_get_client", lambda: FakeClient())

    assert isinstance(asyncio.run(jina_client._request_json("GET", "https://example.com"))[1], dict)
    assert isinstance(asyncio.run(exa_client._request_json("POST", "https://example.com"))[1], dict)
    assert isinstance(asyncio.run(ceramic_client._request_json("POST", "https://example.com"))[1], dict)
    assert isinstance(asyncio.run(tinyfish_client._request_json("GET", "https://example.com"))[1], dict)
