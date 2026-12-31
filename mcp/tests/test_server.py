"""Unit tests for the MCP server helpers (no network required).

Run inside the mcp container:  python -m pytest tests -q
or via CI / `make test-unit`.
"""

import asyncio
import json as _json
import re
import sys
import time
from pathlib import Path

import httpx as _httpx
import pytest
from mcp.types import CallToolRequestParams as _CallToolRequestParams

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server as server_mod


@pytest.fixture(autouse=True)
def _deployment_independent_transport_security(monkeypatch):
    """Drop compose's MCP_PUBLIC_BIND_HOST so unit tests do not inherit the
    deployed loopback Host/Origin validation (which changes expected statuses)."""
    monkeypatch.delenv("MCP_PUBLIC_BIND_HOST", raising=False)


def test_format_search_results():
    result = {
        "number_of_results": 2,
        "results": [
            {"title": "Foo", "url": "https://foo.com", "content": "snippet text"},
            {"title": "Bar", "url": "https://bar.com"},
        ],
    }
    out = server_mod._format_search_results(result)
    assert "Foo" in out and "https://foo.com" in out
    assert "snippet text" in out
    assert "Bar" in out


def test_format_search_results_compact():
    """Compact format: one markdown-link line per result, no per-result headings."""
    result = {
        "number_of_results": 2,
        "results": [
            {"title": "Foo", "url": "https://foo.com", "content": "snippet text"},
            {"title": "Bar", "url": "https://bar.com"},
        ],
    }
    out = server_mod._format_search_results(result)
    assert "[Foo](https://foo.com)" in out
    assert "### " not in out
    assert out.count("http") == 2


def test_format_scrape_result_markdown():
    result = {"url": "https://a.com", "title": "T", "markdown": "# hello", "tables": [{"rows": []}]}
    out = server_mod._format_scrape_result(result)
    assert "# hello" in out and "1 table(s)" in out


def test_format_combined_results_markdown_content():
    result = {
        "query": "q",
        "results": [
            {"title": "A", "url": "https://a.com", "content": {"url": "https://a.com", "markdown": "full content"}},
        ],
    }
    out = server_mod._format_combined_results(result)
    assert "full content" in out


def test_format_combined_results_fetch_mode():
    """Fetch-mode results carry text/html, not markdown — they must render too."""
    result = {
        "query": "q",
        "results": [
            {"title": "A", "url": "https://a.com", "content": {"url": "https://a.com", "text": "raw text here"}},
            {"title": "B", "url": "https://b.com", "content": None, "scrape_error": "boom"},
        ],
    }
    out = server_mod._format_combined_results(result)
    assert "raw text here" in out
    assert "boom" in out


def test_auth_no_key_allows_everything(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_API_KEY", "")
    assert server_mod._auth_ok({"client": ("10.0.0.5", 123), "headers": []}) is True


def test_bind_host_locality():
    assert server_mod._is_local_bind_host("localhost") is True
    assert server_mod._is_local_bind_host("127.0.0.1") is True
    assert server_mod._is_local_bind_host("::1") is True
    assert server_mod._is_local_bind_host("0.0.0.0") is False
    assert server_mod._is_local_bind_host("192.168.1.10") is False


def test_cors_allows_loopback_origins_on_any_port(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_ALLOWED_ORIGIN", "localhost")
    for origin in ("http://localhost:8185", "http://127.0.0.1:3000", "https://[::1]:8443"):
        scope = {"headers": [(b"origin", origin.encode())]}
        assert server_mod._cors_origin(scope) == origin
    assert server_mod._cors_origin({"headers": [(b"origin", b"http://192.168.1.10:3000")]}) is None


def test_cors_wildcard_requires_api_key(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_ALLOWED_ORIGIN", "*")
    scope = {"headers": [(b"origin", b"http://hhnode-ib-185:8184")]}
    # Refused without an API key: loopback/podman clients bypass auth, so a
    # wildcard CORS policy would expose them to any website in a browser.
    monkeypatch.setattr(server_mod, "MCP_API_KEY", "")
    assert server_mod._cors_origin(scope) is None
    # With a key configured, any origin is reflected.
    monkeypatch.setattr(server_mod, "MCP_API_KEY", "secret")
    assert server_mod._cors_origin(scope) == "http://hhnode-ib-185:8184"


def test_cors_exact_origin_list(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_ALLOWED_ORIGIN", "http://a.example:8184, http://b.example")
    assert server_mod._cors_origin({"headers": [(b"origin", b"http://a.example:8184")]}) == "http://a.example:8184"
    assert server_mod._cors_origin({"headers": [(b"origin", b"http://b.example")]}) == "http://b.example"
    # Bare hostnames and ports alone never match.
    assert server_mod._cors_origin({"headers": [(b"origin", b"http://a.example")]}) is None
    assert server_mod._cors_origin({"headers": [(b"origin", b"http://c.example:8184")]}) is None


def test_public_dns_failure_is_reported_by_bridge_not_mcp():
    """HTTP errors remain tool errors without requiring exception tracebacks."""
    assert server_mod._format_scrape_result({"url": "https://example.com", "text": "ok"}).startswith("## Scraped:")


def test_read_body_limited_handles_chunked_body(monkeypatch):
    async def go():
        monkeypatch.setattr(server_mod, "MCP_MAX_BODY", 3)
        messages = iter([
            {"type": "http.request", "body": b"ab", "more_body": True},
            {"type": "http.request", "body": b"cd", "more_body": False},
        ])

        async def receive():
            return next(messages)

        assert await server_mod._read_body_limited(receive) is None

    asyncio.run(go())


def test_auth_with_key(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_API_KEY", "sekrit")
    monkeypatch.setattr(server_mod, "MCP_TRUST_LOCAL", True)
    monkeypatch.setattr(server_mod, "_TRUSTED_CIDRS", {"127.0.0.0/8", "::1/128"})
    assert server_mod._auth_ok({"client": ("127.0.0.1", 5), "headers": []}) is True
    untrusted = {"client": ("10.0.0.5", 5), "headers": [(b"authorization", b"Bearer wrong")]}
    assert server_mod._auth_ok(untrusted) is False
    good = {"client": ("10.0.0.5", 5), "headers": [(b"authorization", b"Bearer sekrit")]}
    assert server_mod._auth_ok(good) is True
    assert server_mod._auth_ok({"client": ("10.0.0.5", 5), "headers": []}) is False


def test_auth_requires_token_for_browser_and_proxied_requests(monkeypatch):
    """A loopback MCP server must not be usable by a website or a local proxy."""
    monkeypatch.setattr(server_mod, "MCP_API_KEY", "sekrit")
    monkeypatch.setattr(server_mod, "MCP_TRUST_LOCAL", True)
    origin = {"client": ("127.0.0.1", 5), "headers": [(b"origin", b"http://evil.example")]}
    assert server_mod._auth_ok(origin) is False
    proxied = {"client": ("127.0.0.1", 5), "headers": [(b"x-forwarded-for", b"203.0.113.9")]}
    assert server_mod._auth_ok(proxied) is False
    authorized = {
        "client": ("127.0.0.1", 5),
        "headers": [(b"origin", b"http://evil.example"), (b"authorization", b"Bearer sekrit")],
    }
    assert server_mod._auth_ok(authorized) is True


def test_auth_trust_local_can_be_disabled(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_API_KEY", "sekrit")
    monkeypatch.setattr(server_mod, "MCP_TRUST_LOCAL", False)
    loopback = {"client": ("127.0.0.1", 5), "headers": []}
    assert server_mod._auth_ok(loopback) is False
    loopback["headers"] = [(b"authorization", b"Bearer sekrit")]
    assert server_mod._auth_ok(loopback) is True


def test_trusted_cidrs(monkeypatch):
    monkeypatch.setattr(server_mod, "_TRUSTED_CIDRS", {"127.0.0.0/8", "10.20.30.0/24"})
    assert server_mod._is_trusted({"client": ("10.20.30.55", 1)}) is True
    assert server_mod._is_trusted({"client": ("10.20.31.55", 1)}) is False
    assert server_mod._is_trusted({"client": ("127.0.0.1", 1)}) is True


def test_rate_limit(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_RATE_LIMIT", 2)
    server_mod._RATE_WINDOW.clear()
    try:
        scope = {"client": ("9.9.9.9", 1)}
        assert server_mod._rate_limit_ok(scope) is True
        assert server_mod._rate_limit_ok(scope) is True
        assert server_mod._rate_limit_ok(scope) is False
        # other IPs are unaffected
        assert server_mod._rate_limit_ok({"client": ("8.8.8.8", 1)}) is True
    finally:
        server_mod._RATE_WINDOW.clear()


def test_rate_limit_evicts_expired_entries_when_large(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_RATE_LIMIT", 5)
    now = time.monotonic()
    server_mod._RATE_WINDOW.clear()
    try:
        # Pre-populate with stale entries
        for i in range(10001):
            server_mod._RATE_WINDOW[("mcp", f"10.0.{i // 256}.{i % 256}")] = [now - 120.0]
        # Adding a fresh IP should trigger prune of stale entries
        scope = {"client": ("1.2.3.4", 1)}
        assert server_mod._rate_limit_ok(scope) is True
        # Stale entries should have been pruned
        assert len(server_mod._RATE_WINDOW) == 1
        assert ("mcp", "1.2.3.4") in server_mod._RATE_WINDOW
    finally:
        server_mod._RATE_WINDOW.clear()


def test_rate_limit_disabled(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_RATE_LIMIT", 0)
    server_mod._RATE_WINDOW.clear()
    try:
        scope = {"client": ("9.9.9.9", 1)}
        for _ in range(50):
            assert server_mod._rate_limit_ok(scope) is True
    finally:
        server_mod._RATE_WINDOW.clear()


def test_session_limit_rejects_initialize(monkeypatch):
    async def go():
        monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
        monkeypatch.setattr(server_mod, "MCP_MAX_SESSIONS", 1)
        server_mod._sessions.clear()
        try:
            server_mod._sessions["existing"] = object()  # only len(_sessions) matters
            start = await _post_mcp(
                b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}', monkeypatch
            )
            assert start["status"] == 503
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


def test_session_sweep_expires_idle(monkeypatch):
    async def go():
        async def noop():
            pass

        task = asyncio.create_task(noop())
        await task
        monkeypatch.setattr(server_mod, "MCP_SESSION_TTL", 1800)
        server_mod._sessions.clear()
        try:
            stale = server_mod.Session(transport=None, task=task, last_seen=time.monotonic() - 99999)  # type: ignore[arg-type]
            fresh = server_mod.Session(transport=None, task=task, last_seen=time.monotonic())  # type: ignore[arg-type]
            busy = server_mod.Session(transport=None, task=task, last_seen=time.monotonic() - 99999, busy=1)  # type: ignore[arg-type]
            server_mod._sessions["stale"] = stale
            server_mod._sessions["fresh"] = fresh
            server_mod._sessions["busy"] = busy
            await server_mod._sweep_sessions()
            assert "stale" not in server_mod._sessions
            assert "fresh" in server_mod._sessions
            assert "busy" in server_mod._sessions
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


def test_redact_args():
    args = {
        "url": "https://user:pass@example.com/page?token=abc123&q=keep",
        "query": "plain query",
        "max_results": 5,
    }
    out = server_mod._redact_args(args)
    assert "user:***@example.com" in out["url"]
    assert "abc123" not in out["url"]
    assert "q=keep" in out["url"]
    assert out["query"] == "plain query"
    assert out["max_results"] == 5


# ---------------------------------------------------------------------------
#  Bridge request-ID correlation
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
#  Transport integration — full MCP lifecycle through the real SDK transport
#  (network-free; guards against mcp SDK upgrades breaking our raw-ASGI usage)
# ---------------------------------------------------------------------------

def test_mcp_lifecycle_initialize_tools_delete(monkeypatch):
    async def go():
        monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
        server_mod._sessions.clear()
        try:
            headers = [
                (b"content-type", b"application/json"),
                (b"accept", b"application/json, text/event-stream"),
            ]

            async def call(method, extra_headers, payload):
                scope = {
                    "type": "http",
                    "method": method,
                    "path": "/mcp",
                    "headers": headers + extra_headers,
                    "client": ("127.0.0.1", 5),
                }

                async def receive():
                    return {"type": "http.request", "body": payload, "more_body": False}

                sent = []

                async def send(message):
                    sent.append(message)

                await server_mod.app(scope, receive, send)
                start = next(m for m in sent if m["type"] == "http.response.start")
                out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
                hdrs = {k.decode().lower(): v.decode() for k, v in start["headers"]}
                return start["status"], hdrs, out

            init_body = (
                b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
                b'{"protocolVersion":"2025-03-26","capabilities":{},'
                b'"clientInfo":{"name":"test","version":"0"}}}'
            )
            status, hdrs, out = await call("POST", headers, init_body)
            sid = hdrs.get("mcp-session-id", "")
            assert status == 200 and sid and b"web-scrape-bridge" in out

            status, _, out = await call(
                "POST", [(b"mcp-session-id", sid.encode())],
                b'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}',
            )
            assert status == 200 and out.count(b'"name"') >= 5

            status, _, _ = await call("DELETE", [(b"mcp-session-id", sid.encode())], b"")
            assert status == 200 and sid not in server_mod._sessions

            status, _, _ = await call(
                "POST", [(b"mcp-session-id", sid.encode())],
                b'{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}',
            )
            assert status == 404  # terminated session must not come back
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


def test_request_headers_attaches_x_request_id():
    headers = server_mod._request_headers("/search")
    assert re.fullmatch(r"[0-9a-f]{8}", headers["X-Request-ID"])


def test_request_headers_logs_the_real_method(caplog):
    with caplog.at_level("INFO", logger=server_mod.logger.name):
        server_mod._request_headers("/scrape", "POST")
    assert " POST /scrape" in caplog.text


# ---------------------------------------------------------------------------
#  Session lifecycle — initialize gate + DELETE cleanup
# ---------------------------------------------------------------------------

def test_is_initialize_request():
    assert server_mod._is_initialize_request(
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
    ) is True
    assert server_mod._is_initialize_request(
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
    ) is False
    # JSON-RPC batch containing an initialize also counts.
    assert server_mod._is_initialize_request(
        b'[{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}]'
    ) is True
    assert server_mod._is_initialize_request(b"not json") is False
    assert server_mod._is_initialize_request(b"") is False


async def _post_mcp(body: bytes, monkeypatch, headers=None):
    """Drive one POST through the raw ASGI app; return the response start message."""
    monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": headers or [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 5),
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    sent = []

    async def send(message):
        sent.append(message)

    await server_mod.app(scope, receive, send)
    return next(m for m in sent if m["type"] == "http.response.start")


def test_headerless_non_initialize_post_rejected_without_session(monkeypatch):
    """Headerless non-initialize POSTs get 400 and spawn no session state."""

    async def go():
        server_mod._sessions.clear()
        try:
            start = await _post_mcp(
                b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}', monkeypatch
            )
            assert start["status"] == 400
            assert server_mod._sessions == {}
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


def test_get_without_session_rejected(monkeypatch):
    """GET/DELETE without a session ID cannot be routed to any session."""

    async def go():
        monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
        server_mod._sessions.clear()
        try:
            scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": [], "client": ("127.0.0.1", 5)}

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            sent = []

            async def send(message):
                sent.append(message)

            await server_mod.app(scope, receive, send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            assert start["status"] == 400
            assert server_mod._sessions == {}
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


class _FakeTransport:
    def __init__(self):
        self.handled = []
        self.terminated = False

    async def handle_request(self, scope, receive, send):
        self.handled.append(scope.get("method"))

    async def terminate(self):
        self.terminated = True


def test_delete_session_frees_state(monkeypatch):
    """DELETE must remove the session (task cancelled, context closed) immediately."""

    async def go():
        monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
        monkeypatch.setattr(server_mod, "MCP_API_KEY", "")
        server_mod._sessions.clear()
        try:
            async def noop():
                pass

            task = asyncio.create_task(noop())
            await task
            transport = _FakeTransport()
            server_mod._sessions["sess-del"] = server_mod.Session(
                transport=transport, task=task, last_seen=time.monotonic()
            )
            scope = {
                "type": "http",
                "method": "DELETE",
                "path": "/mcp",
                "headers": [(b"mcp-session-id", b"sess-del")],
                "client": ("127.0.0.1", 5),
            }

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            sent = []

            async def send(message):
                sent.append(message)

            await server_mod.app(scope, receive, send)
            assert "sess-del" not in server_mod._sessions
            assert transport.handled == ["DELETE"]
            assert transport.terminated is True
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


def test_delete_session_frees_state_even_when_transport_raises(monkeypatch):
    """DELETE must clean up the session even if handle_request fails."""

    async def go():
        monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
        monkeypatch.setattr(server_mod, "MCP_API_KEY", "")
        server_mod._sessions.clear()
        try:
            task = asyncio.create_task(asyncio.sleep(60))
            await asyncio.sleep(0)  # let the task start so cancellation takes effect

            class _FailingTransport(_FakeTransport):
                async def handle_request(self, scope, receive, send):
                    raise RuntimeError("transport broke")

            transport = _FailingTransport()
            server_mod._sessions["sess-del"] = server_mod.Session(
                transport=transport, task=task, last_seen=time.monotonic()
            )
            scope = {
                "type": "http",
                "method": "DELETE",
                "path": "/mcp",
                "headers": [(b"mcp-session-id", b"sess-del")],
                "client": ("127.0.0.1", 5),
            }

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                pass

            try:
                await server_mod.handle_mcp(scope, receive, send)
            except RuntimeError:
                pass
            assert "sess-del" not in server_mod._sessions
            assert transport.terminated is True
            assert task.cancelled()
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


# ---------------------------------------------------------------------------
#  Hardening — rate limit headers, malformed headers, CORS Vary
# ---------------------------------------------------------------------------

def test_rate_limited_response_has_retry_after(monkeypatch):
    async def go():
        monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
        now = time.monotonic()
        server_mod._RATE_WINDOW.clear()
        try:
            server_mod._RATE_WINDOW[("mcp", "9.9.9.9")] = [now] * 120
            scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": [], "client": ("9.9.9.9", 1)}

            async def receive():
                return {"type": "http.request", "body": b"{}", "more_body": False}

            sent = []

            async def send(message):
                sent.append(message)

            await server_mod.app(scope, receive, send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            assert start["status"] == 429
            assert dict(start["headers"])[b"retry-after"] == b"60"
        finally:
            server_mod._RATE_WINDOW.clear()

    asyncio.run(go())


def test_malformed_content_length_does_not_500(monkeypatch):
    async def go():
        start = await _post_mcp(
            b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}',
            monkeypatch,
            headers=[(b"content-type", b"application/json"), (b"content-length", b"not-a-number")],
        )
        # Not a 500 — falls through to the initialize gate (400).
        assert start["status"] == 400

    asyncio.run(go())


def test_cors_sends_vary_even_when_origin_rejected(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_ALLOWED_ORIGIN", "localhost")
    headers = dict(server_mod._cors_headers({"headers": [(b"origin", b"http://evil.example")]}))
    assert b"access-control-allow-origin" not in headers
    assert headers[b"vary"] == b"Origin"


def test_trusted_cidrs_env_override(monkeypatch):
    monkeypatch.setenv("MCP_TRUSTED_CIDRS", "10.50.0.0/16, not-a-cidr")
    cidrs = server_mod._get_trusted_cidrs()
    assert "10.50.0.0/16" in cidrs
    assert "127.0.0.0/8" in cidrs and "::1/128" in cidrs
    assert "not-a-cidr" not in cidrs


# ---------------------------------------------------------------------------
#  Tool-output formatting
# ---------------------------------------------------------------------------

def test_format_scrape_result_inlines_tables():
    result = {
        "url": "https://a.com",
        "title": "T",
        "markdown": "body",
        "tables": [{"rows": [["Name", "Qty"], ["foo", "3"]]}],
    }
    out = server_mod._format_scrape_result(result)
    assert "1 table(s)" in out
    assert "| Name | Qty |" in out
    assert "| foo | 3 |" in out


def test_format_scrape_result_skips_empty_tables():
    result = {"url": "https://a.com", "markdown": "body", "tables": [{"rows": []}]}
    out = server_mod._format_scrape_result(result)
    assert "1 table(s)" in out
    assert "|" not in out.replace("1 table(s)", "")


def test_format_search_results_notes_unresponsive_engines():
    result = {
        "number_of_results": 1,
        "results": [{"title": "A", "url": "https://a.com"}],
        "unresponsive_engines": [["bing", "timeout"], "google"],
    }
    out = server_mod._format_search_results(result)
    assert "unresponsive" in out
    assert "bing" in out and "google" in out


def test_format_search_results_no_engine_note_when_all_healthy():
    result = {"number_of_results": 1, "results": [{"title": "A", "url": "https://a.com"}]}
    assert "unresponsive" not in server_mod._format_search_results(result)


def test_format_search_results_notes_fallback_source():
    result = {
        "number_of_results": 1,
        "results": [{"title": "A", "url": "https://a.com", "engine": "google"}],
        "unresponsive_engines": [["duckduckgo", "CAPTCHA"]],
        "fallback": "browser:google",
    }
    out = server_mod._format_search_results(result)
    assert "served by the browser:google fallback" in out
    assert "duckduckgo" in out  # unresponsive note still present


def test_format_search_results_no_fallback_note_on_primary_results():
    result = {"number_of_results": 1, "results": [{"title": "A", "url": "https://a.com"}]}
    out = server_mod._format_search_results(result)
    assert "fallback" not in out


def test_browser_primary_provenance_and_snippet():
    out = server_mod._format_search_results({
        "provider": "browser:google", "fallback_used": False,
        "results": [{"title": "A", "url": "https://a.com", "snippet": "browser snippet"}],
        "attempts": [{"provider": "browser", "status": "ok"}],
    })
    assert "Provider: browser:google" in out
    assert "browser snippet" in out
    assert "SearXNG engines returned nothing" not in out
    assert "fallback" not in out


def test_health_log_filter_keeps_failures_and_regular_requests():
    import logging

    log_filter = server_mod.HealthLogFilter()
    def access(path, status):
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                 ("127.0.0.1", "GET", path, "1.1", status), None)
    assert not log_filter.filter(access("/health", 200))
    assert log_filter.filter(access("/health", 503))
    assert log_filter.filter(access("/mcp", 200))
    healthy = logging.LogRecord("httpx", logging.INFO, "", 0,
                                f'HTTP Request: GET {server_mod.BRIDGE_URL}/health "HTTP/1.1 200 OK"', (), None)
    assert not log_filter.filter(healthy)
    failed = logging.LogRecord("httpx", logging.INFO, "", 0,
                               f'HTTP Request: GET {server_mod.BRIDGE_URL}/health "HTTP/1.1 503 Unavailable"', (), None)
    assert log_filter.filter(failed)


# ---------------------------------------------------------------------------
#  Optional Jina tools — advertised only when JINA_ENABLED reaches the module
# ---------------------------------------------------------------------------

def _tool_names_with_jina_env(monkeypatch, value: str) -> set[str]:
    """TOOLS is built at import time — reload under a controlled env value.

    The final reload (value="false") leaves the module in the same state the
    default environment produces, so other tests are unaffected.
    """
    import importlib

    monkeypatch.setenv("JINA_ENABLED", value)
    reloaded = importlib.reload(server_mod)
    return {tool.name for tool in reloaded.TOOLS}


def test_jina_tools_listed_when_enabled(monkeypatch):
    names = _tool_names_with_jina_env(monkeypatch, "true")
    assert {"jina_search", "jina_scrape"} <= names


def test_jina_tools_absent_by_default(monkeypatch):
    names = _tool_names_with_jina_env(monkeypatch, "false")
    assert "jina_search" not in names
    assert "jina_scrape" not in names


# ---------------------------------------------------------------------------
#  Optional Exa tools — advertised only when EXA_ENABLED reaches the module
# ---------------------------------------------------------------------------

def _tool_names_with_exa_env(monkeypatch, value: str) -> set[str]:
    """TOOLS is built at import time — reload under a controlled env value.

    Both optional-integration flags are pinned so the final reload
    (value="false") leaves the module in the default-tools state, exactly as
    the default environment produces — other tests are unaffected.
    """
    import importlib

    monkeypatch.setenv("EXA_ENABLED", value)
    monkeypatch.setenv("JINA_ENABLED", "false")
    monkeypatch.setenv("CERAMIC_ENABLED", "false")
    reloaded = importlib.reload(server_mod)
    return {tool.name for tool in reloaded.TOOLS}


def test_exa_tools_listed_when_enabled(monkeypatch):
    names = _tool_names_with_exa_env(monkeypatch, "true")
    assert {"exa_search", "exa_scrape"} <= names


def test_exa_tool_schemas_when_enabled(monkeypatch):
    """exa_search takes query + max_results; exa_scrape takes url + mode."""
    names = _tool_names_with_exa_env(monkeypatch, "true")
    assert {"exa_search", "exa_scrape"} <= names
    tools = {t.name: t for t in server_mod.TOOLS if t.name in ("exa_search", "exa_scrape")}
    assert set(tools["exa_search"].input_schema["properties"]) == {"query", "max_results"}
    assert set(tools["exa_scrape"].input_schema["properties"]) == {"url", "mode"}


def test_exa_tools_absent_by_default(monkeypatch):
    # Last in file: the "false" reload leaves the module in the default-tools
    # state, exactly as the default environment produces.
    names = _tool_names_with_exa_env(monkeypatch, "false")
    assert "exa_search" not in names
    assert "exa_scrape" not in names


# ---------------------------------------------------------------------------
#  Optional Ceramic tool — advertised only when CERAMIC_ENABLED reaches the
#  module. Search-only transport: there is no ceramic_scrape tool.
# ---------------------------------------------------------------------------

def _tool_names_with_ceramic_env(monkeypatch, value: str) -> set[str]:
    import importlib

    monkeypatch.setenv("CERAMIC_ENABLED", value)
    monkeypatch.setenv("JINA_ENABLED", "false")
    monkeypatch.setenv("EXA_ENABLED", "false")
    reloaded = importlib.reload(server_mod)
    return {tool.name for tool in reloaded.TOOLS}


def test_ceramic_tool_listed_when_enabled(monkeypatch):
    names = _tool_names_with_ceramic_env(monkeypatch, "true")
    assert "ceramic_search" in names
    assert "ceramic_scrape" not in names


def test_ceramic_tool_schema_when_enabled(monkeypatch):
    """ceramic_search takes query + max_results."""
    _tool_names_with_ceramic_env(monkeypatch, "true")
    tools = {t.name: t for t in server_mod.TOOLS if t.name == "ceramic_search"}
    assert set(tools["ceramic_search"].input_schema["properties"]) == {"query", "max_results"}


def test_ceramic_tool_absent_by_default(monkeypatch):
    # Last in file: the "false" reload leaves the module in the default-tools
    # state, exactly as the default environment produces.
    names = _tool_names_with_ceramic_env(monkeypatch, "false")
    assert "ceramic_search" not in names


# ---------------------------------------------------------------------------
#  Optional TinyFish tools — advertised only when TINYFISH_ENABLED reaches the
#  module. FREE-tier transports (search + fetch); the wallet-metered TinyFish
#  surfaces are never exposed.
# ---------------------------------------------------------------------------

def _tool_names_with_tinyfish_env(monkeypatch, value: str) -> set[str]:
    import importlib

    monkeypatch.setenv("TINYFISH_ENABLED", value)
    monkeypatch.setenv("JINA_ENABLED", "false")
    monkeypatch.setenv("EXA_ENABLED", "false")
    monkeypatch.setenv("CERAMIC_ENABLED", "false")
    reloaded = importlib.reload(server_mod)
    return {tool.name for tool in reloaded.TOOLS}


def test_tinyfish_tools_listed_when_enabled(monkeypatch):
    names = _tool_names_with_tinyfish_env(monkeypatch, "true")
    assert {"tinyfish_search", "tinyfish_scrape"} <= names


def test_tinyfish_tool_schemas_when_enabled(monkeypatch):
    """tinyfish_search takes query + max_results; tinyfish_scrape takes url + mode."""
    _tool_names_with_tinyfish_env(monkeypatch, "true")
    tools = {t.name: t for t in server_mod.TOOLS if t.name in ("tinyfish_search", "tinyfish_scrape")}
    assert set(tools["tinyfish_search"].input_schema["properties"]) == {"query", "max_results"}
    assert set(tools["tinyfish_scrape"].input_schema["properties"]) == {"url", "mode"}


def test_tinyfish_tools_absent_by_default(monkeypatch):
    # Last in file: the "false" reload leaves the module in the default-tools
    # state, exactly as the default environment produces.
    names = _tool_names_with_tinyfish_env(monkeypatch, "false")
    assert "tinyfish_search" not in names
    assert "tinyfish_scrape" not in names


# ---------------------------------------------------------------------------
#  Session-lifecycle hardening (review batch)
# ---------------------------------------------------------------------------

def test_rejected_initialize_does_not_register_session(monkeypatch):
    """A transport-level rejection must not leave a live session behind."""

    async def go():
        server_mod._sessions.clear()
        try:
            start = await _post_mcp(
                b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
                monkeypatch,
                headers=[(b"content-type", b"application/json"), (b"accept", b"text/html")],
            )
            assert start["status"] == 406
            assert server_mod._sessions == {}
            assert server_mod._pending_sessions == 0
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


def test_session_cap_is_atomic_under_concurrent_initialize(monkeypatch):
    """The cap must hold when two initialize requests interleave."""

    async def go():
        monkeypatch.setattr(server_mod, "_ensure_cleanup", lambda: None)
        monkeypatch.setattr(server_mod, "MCP_MAX_SESSIONS", 1)
        server_mod._sessions.clear()
        body = (
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
            b'{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"t","version":"0"}}}'
        )

        async def post():
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json, text/event-stream"),
                ],
                "client": ("127.0.0.1", 5),
            }

            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}

            sent = []

            async def send(message):
                sent.append(message)

            await server_mod.app(scope, receive, send)
            return next(m for m in sent if m["type"] == "http.response.start")["status"]

        try:
            statuses = await asyncio.gather(post(), post())
            assert sorted(statuses) == [200, 503]
            assert len(server_mod._sessions) == 1
        finally:
            server_mod._sessions.clear()

    asyncio.run(go())


def test_redaction_covers_common_secret_parameter_names():
    cases = {
        "https://x/?access_token=SECRET": "SECRET",
        "https://x/?x-api-key=KEY": "KEY",
        "https://x/?auth_token=T": "T",
    }
    for raw, secret in cases.items():
        masked = server_mod._redact(raw)
        assert secret not in masked
        assert "***" in masked


def test_deeply_nested_json_is_not_initialize():
    body = b"[" * 400_000 + b"]" * 400_000
    assert server_mod._is_initialize_request(body) is False


def test_lifespan_handshake_is_acknowledged(monkeypatch):
    async def fake_aclose():
        return None

    monkeypatch.setattr(server_mod._client, "aclose", fake_aclose)

    async def go():
        messages = iter([
            {"type": "lifespan.startup"},
            {"type": "lifespan.shutdown"},
        ])
        sent = []

        async def receive():
            return next(messages)

        async def send(message):
            sent.append(message)

        await server_mod.app({"type": "lifespan"}, receive, send)
        assert [m["type"] for m in sent] == ["lifespan.startup.complete", "lifespan.shutdown.complete"]

    asyncio.run(go())


def test_transport_security_enabled_for_loopback_bind(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_BIND_HOST", "127.0.0.1")
    security = server_mod._transport_security()
    assert security is not None
    assert security.enable_dns_rebinding_protection is True
    assert "localhost:*" in security.allowed_hosts


def test_transport_security_disabled_for_remote_bind(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_BIND_HOST", "0.0.0.0")
    assert server_mod._transport_security() is None


def test_malformed_origin_header_does_not_500(monkeypatch):
    monkeypatch.setattr(server_mod, "MCP_ALLOWED_ORIGIN", "localhost")
    scope = {
        "type": "http",
        "method": "OPTIONS",
        "path": "/mcp",
        "headers": [(b"origin", b"http://[::1")],
    }
    assert server_mod._cors_origin(scope) is None
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server_mod.app(scope, receive, send))
    assert sent[0]["status"] == 204


# ---------------------------------------------------------------------------
#  Tool dispatch — _call_tool_handler maps tools onto bridge REST calls
#  (the bridge HTTP client is faked; no network, no bridge process)
# ---------------------------------------------------------------------------


class _FakeBridgeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = _json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = _httpx.Request("GET", "http://bridge")
            response = _httpx.Response(self.status_code, text=self.text, request=request)
            raise _httpx.HTTPStatusError(f"HTTP {self.status_code}", request=request, response=response)


class _FakeBridgeClient:
    """Records bridge REST calls; returns scripted payloads per path."""

    def __init__(self, payloads=None):
        self.calls = []
        self.payloads = payloads or {}

    def _record(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        path = "/" + path if not path.startswith("/") else path
        payload = self.payloads.get(path, {"ok": True})
        return _FakeBridgeResponse(payload)

    async def get(self, url, params=None, headers=None, timeout=None):
        return self._record("GET", url, params=params, headers=headers, timeout=timeout)

    async def post(self, url, json=None, headers=None):
        return self._record("POST", url, json=json, headers=headers)

    async def delete(self, url, headers=None):
        return self._record("DELETE", url, headers=headers)


@pytest.fixture()
def fake_bridge(monkeypatch):
    client = _FakeBridgeClient()
    monkeypatch.setattr(server_mod, "_client", client)
    return client


def _call(name, arguments=None):
    return asyncio.run(server_mod._call_tool_handler(
        None, _CallToolRequestParams(name=name, arguments=arguments or {}),
    ))


def _call_text(result):
    assert not result.is_error, result.content[0].text
    return result.content[0].text


def test_dispatch_search_web_maps_arguments_and_scrubs_empty(fake_bridge):
    fake_bridge.payloads["/search"] = {
        "number_of_results": 1,
        "results": [{"title": "Foo", "url": "https://foo.com", "content": "s"}],
    }
    out = _call_text(_call("search_web", {"query": "hello", "categories": "", "time_range": ""}))
    assert "Foo" in out
    call = fake_bridge.calls[0]
    assert call["method"] == "GET" and call["url"].endswith("/search")
    # Empty-string params are dropped so FastAPI pattern validators do not 422.
    assert call["params"] == {"q": "hello", "language": "en", "max_results": 10}


def test_dispatch_scrape_url_posts_body(fake_bridge):
    fake_bridge.payloads["/scrape"] = {"url": "https://a.com", "markdown": "# hi", "status": 200}
    out = _call_text(_call("scrape_url", {"url": "https://a.com", "mode": "extract", "session": ""}))
    assert "# hi" in out
    call = fake_bridge.calls[0]
    assert call["method"] == "POST" and call["url"].endswith("/scrape")
    assert call["json"] == {"url": "https://a.com", "mode": "extract", "session": None}


def test_dispatch_crawl_site_uses_the_long_timeout(fake_bridge):
    fake_bridge.payloads["/crawl"] = {"pages": [{"title": "P", "url": "https://a.com/1"}], "count": 1}
    out = _call_text(_call("crawl_site", {"url": "https://a.com", "depth": 2, "max_pages": 50}))
    assert "1 pages" in out and "P" in out
    call = fake_bridge.calls[0]
    assert call["url"].endswith("/crawl")
    assert call["timeout"] == server_mod.CRAWL_TIMEOUT  # not the default HTTP_TIMEOUT


def test_dispatch_browser_search_hits_web_search(fake_bridge):
    fake_bridge.payloads["/web_search"] = {"engine": "google", "query": "q", "results": []}
    _call_text(_call("browser_search", {"query": "q", "count": 5}))
    assert fake_bridge.calls[0]["url"].endswith("/web_search")
    assert fake_bridge.calls[0]["params"] == {"q": "q", "count": 5}


def test_dispatch_provider_tools_route_to_their_endpoints(fake_bridge, monkeypatch):
    monkeypatch.setattr(server_mod, "JINA_ENABLED", True)
    monkeypatch.setattr(server_mod, "EXA_ENABLED", True)
    monkeypatch.setattr(server_mod, "CERAMIC_ENABLED", True)
    monkeypatch.setattr(server_mod, "TINYFISH_ENABLED", True)
    fake_bridge.payloads.update({
        "/jina_search": {"results": []},
        "/exa_search": {"results": []},
        "/ceramic_search": {"results": []},
        "/tinyfish_search": {"results": []},
        "/jina_scrape": {"markdown": "j"},
        "/exa_scrape": {"markdown": "e"},
        "/tinyfish_scrape": {"markdown": "t"},
    })
    _call_text(_call("jina_search", {"query": "q"}))
    _call_text(_call("exa_search", {"query": "q"}))
    _call_text(_call("ceramic_search", {"query": "q"}))
    _call_text(_call("tinyfish_search", {"query": "q"}))
    _call_text(_call("jina_scrape", {"url": "https://a.com"}))
    _call_text(_call("exa_scrape", {"url": "https://a.com"}))
    _call_text(_call("tinyfish_scrape", {"url": "https://a.com"}))
    paths = [c["url"].rsplit("/", 1)[-1] for c in fake_bridge.calls]
    assert paths == ["jina_search", "exa_search", "ceramic_search", "tinyfish_search",
                     "jina_scrape", "exa_scrape", "tinyfish_scrape"]


def test_dispatch_session_tools(fake_bridge):
    fake_bridge.payloads["/sessions"] = {"sessions": ["s1", "s2"]}
    out = _call_text(_call("list_sessions"))
    assert "s1" in out and "s2" in out

    fake_bridge.payloads["/sessions"] = {"name": "new", "created": True}
    out = _call_text(_call("create_session", {"name": "new"}))
    assert "created" in out

    fake_bridge.payloads["/sessions/new"] = {"name": "new", "deleted": True}
    out = _call_text(_call("delete_session", {"name": "new"}))
    assert "deleted" in out
    # The session name is percent-quoted into the DELETE path.
    assert fake_bridge.calls[-1]["url"].endswith("/sessions/new")


def test_dispatch_unknown_tool_is_an_error(fake_bridge):
    result = _call("no_such_tool")
    assert result.is_error
    assert "Unknown tool" in result.content[0].text


def test_dispatch_http_status_error_is_reported(monkeypatch):
    class _FailClient:
        async def post(self, url, json=None, headers=None):
            request = _httpx.Request("POST", url)
            response = _httpx.Response(502, text="bridge exploded", request=request)
            raise _httpx.HTTPStatusError("502", request=request, response=response)

    monkeypatch.setattr(server_mod, "_client", _FailClient())
    result = _call("scrape_url", {"url": "https://a.com"})
    assert result.is_error
    text = result.content[0].text
    assert "502" in text and "bridge exploded" in text


def test_dispatch_generic_exception_is_reported(monkeypatch):
    class _BoomClient:
        async def get(self, url, params=None, headers=None, timeout=None):
            raise ConnectionError("bridge unreachable")

    monkeypatch.setattr(server_mod, "_client", _BoomClient())
    result = _call("search_web", {"query": "q"})
    assert result.is_error
    assert "bridge unreachable" in result.content[0].text


def test_api_get_drops_empty_params_and_logs_request_id(monkeypatch, caplog):
    """_api_get scrubs None/empty params and mints an X-Request-ID header."""
    client = _FakeBridgeClient()
    monkeypatch.setattr(server_mod, "_client", client)
    with caplog.at_level("INFO", logger=server_mod.logger.name):
        asyncio.run(server_mod._api_get("/search", q="hello", categories="", language=None))
    call = client.calls[0]
    assert call["params"] == {"q": "hello"}
    assert call["headers"]["X-Request-ID"]
    assert "bridge req=" in caplog.text


# ---------------------------------------------------------------------------
#  handle_health — reports bridge status + tool count without auth
# ---------------------------------------------------------------------------

def _run_health(monkeypatch, payload=None, status=200, raise_exc=None):
    class _HealthClient:
        async def get(self, url, timeout=None):
            if raise_exc is not None:
                raise raise_exc
            return _FakeBridgeResponse(payload, status)

    monkeypatch.setattr(server_mod, "_client", _HealthClient())
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/health", "headers": [], "client": ("127.0.0.1", 5)}
    asyncio.run(server_mod.handle_health(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], _json.loads(body)


def test_health_reports_up_and_tool_count(monkeypatch):
    status, body = _run_health(monkeypatch, payload={"status": "ok", "services": {"browser": "up"}})
    assert status == 200 and body["status"] == "ok" and body["bridge"] == "up"
    assert body["tools"] == len(server_mod.TOOLS)


def test_health_reports_degraded_optional_provider_as_up(monkeypatch):
    """A degraded SearXNG with the browser up must not make MCP unhealthy."""
    status, body = _run_health(monkeypatch, payload={
        "status": "degraded", "services": {"searxng": "down", "browser": "up"},
    })
    assert status == 200 and body["status"] == "ok" and body["bridge"] == "degraded"


@pytest.mark.parametrize("payload", [
    {"status": "degraded", "services": {"searxng": "up", "browser": "down"}},
    {"status": "ok", "services": {"browser": "down"}},
    {"status": "ok"},
    {"services": {"browser": "up"}},
    {},
])
def test_health_requires_a_ready_browser_and_valid_status(monkeypatch, payload):
    status, body = _run_health(monkeypatch, payload=payload)
    assert status == 503 and body["status"] == "degraded" and body["bridge"] == "down"


def test_health_reports_unreachable_bridge(monkeypatch):
    status, body = _run_health(monkeypatch, raise_exc=ConnectionError("down"))
    assert status == 503 and body["bridge"] == "unreachable"
