"""MCP server (Streamable HTTP) — exposes search + scrape tools over HTTP.

Runs inside a container on port 9100. opencode connects as a remote MCP:

    { "mcp": { "web-scrape": { "type": "remote", "url": "http://localhost:9100/mcp" } } }

Calls the bridge REST API at http://bridge:8000 — no heavy deps, just httpx + mcp.
Uses the Streamable HTTP transport (the MCP standard since protocol version 2025-03-26),
which replaces the deprecated HTTP+SSE transport.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass
from urllib.parse import quote, urlparse

import httpx
from mcp.server.streamable_http import StreamableHTTPServerTransport
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from mcp.server import Server

logging.basicConfig(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


class HealthLogFilter(logging.Filter):
    """Suppress successful routine probes; retain degraded/error responses."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            _, method, path, _, status = record.args
            if method == "GET" and path.split("?", 1)[0] == "/health" and status == 200:
                return False
        message = record.getMessage()
        return not (record.name == "httpx" and f"GET {BRIDGE_URL}/health " in message
                    and '"HTTP/1.1 200 OK"' in message)


def _configure_health_logging() -> None:
    for name in ("", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            if not any(isinstance(item, HealthLogFilter) for item in handler.filters):
                handler.addFilter(HealthLogFilter())

BRIDGE_URL = os.environ.get("BRIDGE_URL", "http://bridge:8000")
_configure_health_logging()
HTTP_TIMEOUT = float(os.environ.get("BRIDGE_TIMEOUT", "120"))
CRAWL_TIMEOUT = float(os.environ.get("MCP_CRAWL_TIMEOUT", "1810"))
MCP_PORT = int(os.environ.get("MCP_PORT", "9100"))
MCP_LISTEN_HOST = os.environ.get("MCP_LISTEN_HOST", "0.0.0.0").strip()
MCP_PUBLIC_BIND_HOST = os.environ.get("MCP_PUBLIC_BIND_HOST", "127.0.0.1").strip()
MCP_API_KEY = os.environ.get("MCP_API_KEY", "").strip()

# Token budget for tool results (snippet / single-scrape / combined-scrape chars)
MCP_SNIPPET_CHARS = int(os.environ.get("MCP_SNIPPET_CHARS", "300"))
MCP_CONTENT_CHARS = int(os.environ.get("MCP_CONTENT_CHARS", "5000"))
MCP_COMBINED_CHARS = int(os.environ.get("MCP_COMBINED_CHARS", "1200"))

# Optional Jina AI integration — the tools are only advertised when the bridge
# has the integration enabled (same .env flag, passed through compose). Off by
# default: a paid third-party API must not surface in the tool list silently.
JINA_ENABLED = os.environ.get("JINA_ENABLED", "false").strip().lower() not in ("", "0", "false", "no", "off")

# Optional Exa (exa.ai) integration — same pattern as Jina: advertised only
# when the bridge has it enabled (same .env flag, passed through compose).
EXA_ENABLED = os.environ.get("EXA_ENABLED", "false").strip().lower() not in ("", "0", "false", "no", "off")

# Optional Ceramic (ceramic.ai) integration — same pattern; search-only
# transport (the API has no contents endpoint).
CERAMIC_ENABLED = os.environ.get("CERAMIC_ENABLED", "false").strip().lower() not in ("", "0", "false", "no", "off")

# Optional TinyFish (tinyfish.ai) integration — same pattern; FREE-tier
# transports only (search + fetch; the wallet-metered surfaces are never exposed).
TINYFISH_ENABLED = os.environ.get("TINYFISH_ENABLED", "false").strip().lower() not in ("", "0", "false", "no", "off")

# Security knobs
MCP_SESSION_TTL = float(os.environ.get("MCP_SESSION_TTL", "1800"))  # idle session lifetime (s)
MCP_RATE_LIMIT = max(0, int(os.environ.get("MCP_RATE_LIMIT", "120")))  # requests/minute/IP, 0 = unlimited
MCP_MAX_BODY = max(0, int(os.environ.get("MCP_MAX_BODY", "1048576")))  # max request body bytes
MCP_ALLOWED_ORIGIN = os.environ.get("MCP_ALLOWED_ORIGIN", "localhost").strip()
# Extra Host header values accepted by DNS-rebinding protection (comma list;
# only consulted while the public bind is loopback).
MCP_ALLOWED_HOSTS = os.environ.get("MCP_ALLOWED_HOSTS", "").strip()
# Local/podman-forwarded clients bypass the bearer token by default. Disable
# this when a loopback reverse proxy fronts the server (the proxy's source is
# loopback, so every remote client would otherwise look local).
MCP_TRUST_LOCAL = os.environ.get("MCP_TRUST_LOCAL", "true").strip().lower() not in ("", "0", "false", "no", "off")
# Bound the number of live MCP sessions/transports (0 = unlimited).
MCP_MAX_SESSIONS = max(0, int(os.environ.get("MCP_MAX_SESSIONS", "128")))


def _is_local_bind_host(host: str) -> bool:
    """Return whether a host-side bind is local-only."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


if MCP_API_KEY and "change-me" in MCP_API_KEY.lower():
    raise RuntimeError(
        "MCP_API_KEY is still the published template placeholder — run 'make init' to generate one"
    )

if not MCP_API_KEY:
    logger.warning(
        "MCP_API_KEY is NOT set — authentication is DISABLED. Anyone who can reach this "
        "server can use it. Set MCP_API_KEY in .env (make init generates one)."
    )
    if not _is_local_bind_host(MCP_PUBLIC_BIND_HOST) or not MCP_TRUST_LOCAL:
        raise RuntimeError(
            "MCP_API_KEY is required when MCP_PUBLIC_BIND_HOST is not localhost or MCP_TRUST_LOCAL=false"
        )

server = Server("web-scrape-bridge")


# ---------------------------------------------------------------------------
#  Bridge REST API client — shared connection pool (no per-call clients)
# ---------------------------------------------------------------------------

_client = httpx.AsyncClient(timeout=HTTP_TIMEOUT)


async def _api_get(path: str, **params) -> dict:
    # Drop empty-string/None params so FastAPI's pattern validators don't reject them
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    resp = await _client.get(f"{BRIDGE_URL}{path}", params=clean, headers=_request_headers(path, "GET"),
                             timeout=CRAWL_TIMEOUT if path == "/crawl" else HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


async def _api_post(path: str, body: dict) -> dict:
    resp = await _client.post(f"{BRIDGE_URL}{path}", json=body, headers=_request_headers(path, "POST"))
    resp.raise_for_status()
    return resp.json()


async def _api_delete(path: str) -> dict:
    headers = _request_headers(path, "DELETE")
    resp = await _client.delete(f"{BRIDGE_URL}{path}", headers=headers)
    resp.raise_for_status()
    return resp.json()


def _request_headers(path: str, method: str = "GET") -> dict[str, str]:
    """Attach an X-Request-ID that the bridge echoes back and logs as req=...

    Tool handlers run inside the long-lived server task, not the per-request
    task, so the per-request req= tag can't be threaded down here. Instead a
    bridge-scoped ID is minted per REST call and logged as `bridge req=...`;
    grepping that ID matches the bridge's log tag and X-Request-ID header.
    """
    rid = uuid.uuid4().hex[:8]
    logger.info("bridge req=%s %s %s", rid, method, path)
    return {"X-Request-ID": rid}


# ---------------------------------------------------------------------------
#  MCP tools
# ---------------------------------------------------------------------------

TOOLS: list[Tool] = [
    Tool(
        name="search_web",
            description="Search the web via the configured browser/SearXNG provider chain. Returns titles, URLs, snippets and provider/failure metadata.",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query string"},
                "categories": {"type": "string", "description": "Comma-separated categories: general, it, images, news, etc."},
                "language": {"type": "string", "description": "Language code (e.g. 'en', 'all')", "default": "en"},
                "max_results": {"type": "integer", "description": "Max results to return (1-50)", "default": 10},
                "time_range": {"type": "string", "enum": ["day", "week", "month", "year"], "description": "Time range filter — day, week, month, or year."},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="scrape_url",
        description="Scrape a URL via the Camoufox stealth browser (bypasses Cloudflare, DataDome, PerimeterX, Akamai). Clean markdown (extract) or raw HTML+text (fetch). Pass `session` (created via create_session) to reuse login cookies.",
        inputSchema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL to scrape"},
                "mode": {"type": "string", "enum": ["extract", "fetch"], "description": "'extract' = clean markdown+tables, 'fetch' = raw HTML+text", "default": "extract"},
                "session": {"type": "string", "description": "Named session (see create_session) for login persistence", "default": ""},
            },
            "required": ["url"],
        },
    ),
    Tool(
        name="search_and_scrape",
            description="Search via the configured provider chain, then scrape top results for full page markdown (Exa-style combined endpoint).",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "categories": {"type": "string", "description": "SearXNG categories"},
                "language": {"type": "string", "default": "en"},
                "max_results": {"type": "integer", "description": "How many results to scrape (1-50, default 3)", "default": 3},
                "scrape_mode": {"type": "string", "enum": ["extract", "fetch"], "default": "extract", "description": "'extract' = clean markdown+tables, 'fetch' = raw HTML+text"},
                "session": {"type": "string", "description": "Named session (see create_session) for login persistence", "default": ""},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="crawl_site",
        description="Crawl a whole website via the stealth browser (SPA/JS-aware, lazy-loading handled). Returns discovered pages and a sitemap.",
        inputSchema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Root URL to crawl"},
                "depth": {"type": "integer", "description": "Crawl depth (1 = just the given page)", "default": 2},
                "max_pages": {"type": "integer", "description": "Max pages to collect (1-200)", "default": 50},
                "session": {"type": "string", "description": "Named session (see create_session) to crawl behind a logged-in profile", "default": ""},
            },
            "required": ["url"],
        },
    ),
    Tool(
        name="browser_search",
        description="Web search through the Camoufox stealth browser (real-browser SERP, not SearXNG). Use when SearXNG engines are rate-limited.",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "count": {"type": "integer", "description": "Number of results (1-30)", "default": 10},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="create_session",
        description="Create a named long-lived browser session (login persistence). Seed cookies via the bridge REST endpoint POST /sessions/{name}/cookies, then reuse them on later scrape_url/search_and_scrape/crawl_site calls.",
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Session name ([A-Za-z0-9._-], max 64 chars)"},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="delete_session",
        description="Close and forget a named browser session (drops its cookies).",
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Session name"},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="list_sessions",
        description="List the names of live browser sessions.",
        inputSchema={"type": "object", "properties": {}},
    ),
]

# Optional Jina AI tools — appended only when the integration is enabled
# (JINA_ENABLED in .env, mirrored into the mcp container by compose). When
# disabled the tools stay out of tools/list; calling them anyway still fails
# cleanly (the bridge answers 503 with an explanatory message).
if JINA_ENABLED:
    TOOLS += [
        Tool(
            name="jina_search",
            description="Search via the Jina AI Search API (s.jina.ai) — optional transport (JINA_ENABLED), also applied automatically as the last-resort search fallback. Requires JINA_API_KEY; each request bills >=10k tokens server-side.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "max_results": {"type": "integer", "description": "Max results (1-20, default 5)", "default": 5},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="jina_scrape",
            description="Scrape a URL via the Jina AI Reader API (r.jina.ai) — cloud-rendered markdown (extract) or raw HTML+text (fetch). Optional transport (JINA_ENABLED); useful when the stealth browser cannot serve a WAF-protected page.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to scrape"},
                    "mode": {"type": "string", "enum": ["extract", "fetch"], "description": "'extract' = clean markdown, 'fetch' = raw HTML+text", "default": "extract"},
                },
                "required": ["url"],
            },
        ),
    ]

# Optional Exa tools — appended only when the integration is enabled
# (EXA_ENABLED in .env, mirrored into the mcp container by compose). When
# disabled they stay out of tools/list; calling them anyway still fails
# cleanly (the bridge answers 503 with an explanatory message). api.exa.ai
# has no anonymous tier — every call fails 401 without EXA_API_KEY.
if EXA_ENABLED:
    TOOLS += [
        Tool(
            name="exa_search",
            description="Search via the Exa API (exa.ai neural/keyword web search with clean page content) — optional transport (EXA_ENABLED), also applied automatically as a last-resort search fallback after Jina. Requires EXA_API_KEY.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural-language search query — describe the ideal page, not keywords"},
                    "max_results": {"type": "integer", "description": "Max results (1-20, default 5)", "default": 5},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="exa_scrape",
            description="Fetch a URL's cleaned page text via the Exa Contents API — cloud-fetched content when the stealth browser (and the Jina reader) cannot serve a page. Optional transport (EXA_ENABLED); requires EXA_API_KEY. Exa never returns raw HTML — fetch mode degrades to the cleaned text.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to fetch"},
                    "mode": {"type": "string", "enum": ["extract", "fetch"], "description": "'extract' = clean markdown, 'fetch' = cleaned text (no raw HTML)", "default": "extract"},
                },
                "required": ["url"],
            },
        ),
    ]

# Optional Ceramic tool — appended only when the integration is enabled
# (CERAMIC_ENABLED in .env, mirrored into the mcp container by compose).
# Search-only: api.ceramic.ai has no contents endpoint, so there is no
# ceramic_scrape. When disabled the tool stays out of tools/list; calling it
# anyway still fails cleanly (the bridge answers 503 with an explanatory
# message). api.ceramic.ai has no anonymous tier — every call fails 401
# without CERAMIC_API_KEY.
if CERAMIC_ENABLED:
    TOOLS += [
        Tool(
            name="ceramic_search",
            description="Search via the Ceramic API (ceramic.ai keyword web search with page-content snippets) — optional transport (CERAMIC_ENABLED), also applied automatically as the last-resort search fallback after Exa. Requires CERAMIC_API_KEY. Search-only: Ceramic has no contents endpoint.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keyword search query (1-50 words)"},
                    "max_results": {"type": "integer", "description": "Max results (1-20, default 5)", "default": 5},
                },
                "required": ["query"],
            },
        ),
    ]


# Optional TinyFish tools — appended only when the integration is enabled
# (TINYFISH_ENABLED in .env, mirrored into the mcp container by compose).
# FREE-tier transports: search (12k queries/day) and fetch (1k URLs/day) are
# free on every account; the wallet-metered TinyFish surfaces (automation,
# datasets, deep research, monitors) are deliberately not exposed. When
# disabled the tools stay out of tools/list; calling them anyway still fails
# cleanly (the bridge answers 503 with an explanatory message). The REST API
# has no anonymous tier — every call fails 401 without TINYFISH_API_KEY.
if TINYFISH_ENABLED:
    TOOLS += [
        Tool(
            name="tinyfish_search",
            description="Search via the TinyFish Search API (tinyfish.ai keyword web search) — optional transport (TINYFISH_ENABLED), also applied automatically as the first cloud search fallback (before the paid Jina/Exa/Ceramic stages). Requires TINYFISH_API_KEY. Free tier: 12,000 queries/day.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "max_results": {"type": "integer", "description": "Max results (1-20, default 5; the API returns a fixed page, sliced client-side)", "default": 5},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="tinyfish_scrape",
            description="Fetch a URL's extracted content via the TinyFish Fetch API — free-tier cloud-fetched content (1,000 URLs/day) when the stealth browser cannot serve a page; consulted before the paid Jina/Exa readers. Requires TINYFISH_API_KEY.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to fetch"},
                    "mode": {"type": "string", "enum": ["extract", "fetch"], "description": "'extract' = clean markdown, 'fetch' = semantic HTML + derived text", "default": "extract"},
                },
                "required": ["url"],
            },
        ),
    ]


async def _list_tools_handler(_ctx, _params):
    return ListToolsResult(tools=TOOLS)


_URL_CREDS = re.compile(r"//([^/@:]+):([^/@]+)@")
_ENC_CREDS = re.compile(r"(%2F%2F[^/?#]*?:)[^/?#%]*(%40)", re.IGNORECASE)
_SECRET_NAME = r"[A-Za-z0-9_.\-]*(?:token|key|secret|auth|password|passwd|sig|credential)[A-Za-z0-9_.\-]*"
_SENSITIVE_PARAM = re.compile(r"(?P<prefix>[?&;])(?P<name>" + _SECRET_NAME + r")=[^&#;\s]*", re.IGNORECASE)
_ENC_PARAM = re.compile(r"(?P<prefix>%3F|%26|%3B)(?P<name>" + _SECRET_NAME + r")%3D[^&#;\s]*", re.IGNORECASE)


def _redact(value: str) -> str:
    """Mask embedded credentials and secret query parameters before logging."""
    value = _ENC_PARAM.sub(lambda m: f"{m.group('prefix')}{m.group('name')}%3D***", value)
    value = _SENSITIVE_PARAM.sub(lambda m: f"{m.group('prefix')}{m.group('name')}=***", value)
    value = _ENC_CREDS.sub(r"\1***\2", value)
    return _URL_CREDS.sub(r"//\1:***@", value)


def _redact_args(arguments: dict) -> dict:
    return {k: (_redact(v) if isinstance(v, str) else v) for k, v in arguments.items()}


async def _call_tool_handler(_ctx, params: CallToolRequestParams) -> CallToolResult:
    name = params.name
    arguments = params.arguments or {}
    logger.info("MCP tool called: %s args=%s", name, _redact_args(arguments))

    try:
        if name == "search_web":
            result = await _api_get(
                "/search",
                q=arguments["query"],
                categories=arguments.get("categories", ""),
                language=arguments.get("language", "en"),
                max_results=arguments.get("max_results", 10),
                time_range=arguments.get("time_range", ""),
            )
            return CallToolResult(content=[TextContent(type="text", text=_format_search_results(result))])

        elif name == "scrape_url":
            result = await _api_post("/scrape", {
                "url": arguments["url"],
                "mode": arguments.get("mode", "extract"),
                "session": arguments.get("session") or None,
            })
            return CallToolResult(content=[TextContent(type="text", text=_format_scrape_result(result))])

        elif name == "search_and_scrape":
            result = await _api_post("/search_and_scrape", {
                "query": arguments["query"],
                "categories": arguments.get("categories"),
                "language": arguments.get("language", "en"),
                "max_results": arguments.get("max_results", 3),
                "scrape_mode": arguments.get("scrape_mode", "extract"),
                "session": arguments.get("session") or None,
            })
            return CallToolResult(content=[TextContent(type="text", text=_format_combined_results(result))])

        elif name == "crawl_site":
            result = await _api_get(
                "/crawl",
                url=arguments["url"],
                depth=arguments.get("depth", 2),
                max_pages=arguments.get("max_pages", 50),
                session=arguments.get("session") or "",
            )
            return CallToolResult(content=[TextContent(type="text", text=_format_crawl_result(result))])

        elif name == "browser_search":
            result = await _api_get(
                "/web_search",
                q=arguments["query"],
                count=arguments.get("count", 10),
            )
            return CallToolResult(content=[TextContent(type="text", text=_format_search_results(result))])

        elif name == "jina_search":
            result = await _api_get(
                "/jina_search",
                q=arguments["query"],
                max_results=arguments.get("max_results", 5),
            )
            return CallToolResult(content=[TextContent(type="text", text=_format_search_results(result))])

        elif name == "jina_scrape":
            result = await _api_post("/jina_scrape", {
                "url": arguments["url"],
                "mode": arguments.get("mode", "extract"),
            })
            return CallToolResult(content=[TextContent(type="text", text=_format_scrape_result(result))])

        elif name == "exa_search":
            result = await _api_get(
                "/exa_search",
                q=arguments["query"],
                max_results=arguments.get("max_results", 5),
            )
            return CallToolResult(content=[TextContent(type="text", text=_format_search_results(result))])

        elif name == "exa_scrape":
            result = await _api_post("/exa_scrape", {
                "url": arguments["url"],
                "mode": arguments.get("mode", "extract"),
            })
            return CallToolResult(content=[TextContent(type="text", text=_format_scrape_result(result))])

        elif name == "ceramic_search":
            result = await _api_get(
                "/ceramic_search",
                q=arguments["query"],
                max_results=arguments.get("max_results", 5),
            )
            return CallToolResult(content=[TextContent(type="text", text=_format_search_results(result))])

        elif name == "tinyfish_search":
            result = await _api_get(
                "/tinyfish_search",
                q=arguments["query"],
                max_results=arguments.get("max_results", 5),
            )
            return CallToolResult(content=[TextContent(type="text", text=_format_search_results(result))])

        elif name == "tinyfish_scrape":
            result = await _api_post("/tinyfish_scrape", {
                "url": arguments["url"],
                "mode": arguments.get("mode", "extract"),
            })
            return CallToolResult(content=[TextContent(type="text", text=_format_scrape_result(result))])

        elif name == "create_session":
            result = await _api_post("/sessions", {"name": arguments["name"]})
            state = "created" if result.get("created") else "already exists"
            return CallToolResult(content=[TextContent(type="text", text=f"Session '{result['name']}' {state}. Pass session='{result['name']}' to scrape_url / search_and_scrape / crawl_site to reuse its cookies.")])

        elif name == "delete_session":
            result = await _api_delete(f"/sessions/{quote(str(arguments['name']), safe='')}")
            return CallToolResult(content=[TextContent(type="text", text=f"Session '{result['name']}' deleted.")])

        elif name == "list_sessions":
            result = await _api_get("/sessions")
            sessions = result.get("sessions", [])
            if not sessions:
                return CallToolResult(content=[TextContent(type="text", text="No live sessions. Create one with create_session.")])
            return CallToolResult(content=[TextContent(type="text", text="Live sessions: " + ", ".join(sessions))])

        else:
            return CallToolResult(
                content=[TextContent(type="text", text=f"Unknown tool: {name}")],
                is_error=True,
            )

    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Tool %s HTTP error: %s %s",
            name,
            exc.response.status_code,
            _redact(exc.response.text[:500]),
        )
        return CallToolResult(
            content=[TextContent(type="text", text=f"Error in {name}: {exc.response.status_code} {exc.response.text[:500]}")],
            is_error=True,
        )
    except Exception as exc:
        logger.exception("Tool %s failed", name)
        return CallToolResult(content=[TextContent(type="text", text=f"Error in {name}: {exc}")], is_error=True)


server.add_request_handler("tools/list", PaginatedRequestParams, _list_tools_handler)
server.add_request_handler("tools/call", CallToolRequestParams, _call_tool_handler)


# ---------------------------------------------------------------------------
#  Auth — bearer token for remote connections, local subnet bypass
# ---------------------------------------------------------------------------


def _get_trusted_cidrs() -> set[str]:
    """Compute trusted networks: loopback + this container's own /24 subnets.

    Podman forwards host connections (localhost:9100) through the bridge gateway,
    which lives on the same subnet as the container. Trusting that subnet lets
    host-side tooling (make test, local AI agents) connect without a token,
    while LAN clients on a different subnet still must authenticate.

    Set MCP_TRUSTED_CIDRS (comma-separated CIDRs) to override auto-detection —
    e.g. tighten it to just loopback, or widen it to a known podman network.
    Unparseable entries are ignored with a warning.
    """
    cidrs = {"127.0.0.0/8", "::1/128"}
    override = os.environ.get("MCP_TRUSTED_CIDRS", "").strip()
    if override:
        for entry in override.split(","):
            entry = entry.strip()
            if not entry:
                continue
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError:
                logger.warning("Ignoring invalid MCP_TRUSTED_CIDRS entry: %s", entry)
                continue
            cidrs.add(entry)
        return cidrs
    # Trust exactly the addresses that legitimately reach us without a token:
    # our own container address, the network gateway (host-published ports are
    # SNATed to it), and the bridge we call. Trusting the whole /24 would also
    # trust every other service on the runtime network — on the Apple runtime
    # all services share one network, so a compromised container could drive
    # the MCP server tokenlessly.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            octets = ip.split(".")
            cidrs.add(f"{ip}/32")
            cidrs.add(".".join(octets[:3]) + ".1/32")
            break
    except Exception:
        pass
    bridge_host = urlparse(BRIDGE_URL).hostname or ""
    if bridge_host:
        try:
            for info in socket.getaddrinfo(bridge_host, None, socket.AF_INET):
                cidrs.add(f"{info[4][0]}/32")
        except OSError:
            pass
    return cidrs


# Computed on FIRST USE, not at import: _get_trusted_cidrs() resolves the
# container hostname and the bridge host, and an import-time DNS lookup would
# make every `import server` (including test collection) network-dependent.
# Tests may still monkeypatch this global directly; the accessor honours any
# value that is not None.
_TRUSTED_CIDRS: set[str] | None = None


def _trusted_cidrs() -> set[str]:
    global _TRUSTED_CIDRS
    if _TRUSTED_CIDRS is None:
        _TRUSTED_CIDRS = _get_trusted_cidrs()
    return _TRUSTED_CIDRS


def _header_map(scope) -> dict[str, str]:
    """HTTP headers as a lowercase map; Latin-1 never raises on raw bytes."""
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


def _is_trusted(scope) -> bool:
    """True if the request originates from a trusted (local/podman-forwarded) address."""
    if not MCP_TRUST_LOCAL:
        return False
    client = scope.get("client")
    if not client:
        return False
    host = client[0]
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in ipaddress.ip_network(cidr, strict=False) for cidr in _trusted_cidrs())


def _auth_ok(scope) -> bool:
    """Check bearer token. Local clients bypass it unless the request is proxied.

    Browser-originated requests (``Origin``) and reverse-proxied requests
    (``X-Forwarded-For``/``Forwarded``) always need the token: otherwise any
    website could use a loopback MCP server, or a loopback TLS proxy would make
    every remote client look local.
    """
    if not MCP_API_KEY:
        return True
    headers = _header_map(scope)
    proxied = bool(headers.get("origin") or headers.get("x-forwarded-for") or headers.get("forwarded"))
    if not proxied and _is_trusted(scope):
        return True
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        return hmac.compare_digest(token.encode("utf-8"), MCP_API_KEY.encode("utf-8"))
    return False


# ---------------------------------------------------------------------------
#  Rate limiting — sliding window per client IP
# ---------------------------------------------------------------------------

_RATE_WINDOW: dict[tuple[str, str], list[float]] = {}
_RATE_WINDOW_MAX_KEYS = 10_000


def _rate_limit_ok(scope, bucket: str = "mcp") -> bool:
    """True if the request is within the per-(bucket, IP) rate limit (MCP_RATE_LIMIT/min).

    /health has its own bucket so monitoring probes cannot consume the budget
    of real MCP calls (and cannot be used to exhaust it for other clients).
    """
    global _RATE_WINDOW
    if MCP_RATE_LIMIT <= 0:
        return True
    client = scope.get("client")
    ip = client[0] if client else "unknown"
    now = time.monotonic()
    key = (bucket, ip)
    hits = [t for t in _RATE_WINDOW.get(key, []) if now - t < 60.0]
    if len(hits) >= MCP_RATE_LIMIT:
        _RATE_WINDOW[key] = hits
        return False
    hits.append(now)
    _RATE_WINDOW[key] = hits
    if len(_RATE_WINDOW) > _RATE_WINDOW_MAX_KEYS:
        # Drop expired buckets first; if that is not enough, evict the least
        # recently active ones so a spoofed-IP flood cannot grow this map.
        fresh = {k: v for k, v in _RATE_WINDOW.items() if any(now - t < 60.0 for t in v)}
        if len(fresh) > _RATE_WINDOW_MAX_KEYS:
            keep = sorted(fresh, key=lambda k: fresh[k][-1], reverse=True)[:_RATE_WINDOW_MAX_KEYS]
            fresh = {k: fresh[k] for k in keep}
        _RATE_WINDOW = fresh
    return True


# ---------------------------------------------------------------------------
#  Session lifecycle — expire idle sessions so they can't leak forever
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
#  Formatting helpers
# ---------------------------------------------------------------------------

def _format_search_results(result: dict) -> str:
    """Compact format: one markdown link line per result (fewer tokens than
    heading-per-result, and the URL stays clickable)."""
    results = result.get("results", [])
    total = result.get("number_of_results", len(results))
    lines = [f"## Search Results ({total} total)", ""]
    for i, r in enumerate(results, 1):
        title = r.get("title", "Untitled")
        url = r.get("url", "")
        snippet = (r.get("content") or r.get("snippet") or "").strip()
        if snippet:
            snippet = snippet[:MCP_SNIPPET_CHARS]
        line = f"{i}. [{title}]({url})"
        if snippet:
            line += f" — {snippet}"
        if r.get("engine"):
            line += f" (engine: {r['engine']})"
        lines.append(line)
    unresponsive = _unresponsive_engines(result)
    if unresponsive:
        # Partial results must not read as complete ones — say which engines
        # failed so agents know the list may be incomplete.
        lines.append("")
        lines.append(f"Note: some engines were unresponsive and their results are missing: {unresponsive}")
    provider = result.get("provider")
    if provider:
        lines.append(f"\nProvider: {provider}")
    fallback = result.get("fallback") if result.get("fallback_used", True) else None
    if fallback:
        # The result list came from a fallback path (bing / stealth-browser
        # SERP), not the normal SearXNG merge — say so explicitly.
        lines.append("")
        lines.append(f"Note: these results were served by the {fallback} fallback.")
    skipped = [a["provider"] for a in result.get("attempts", []) if a.get("reason") == "unsupported filters"]
    if skipped:
        lines.append(f"Note: providers skipped because they cannot enforce the requested filters: {', '.join(skipped)}")
    return "\n".join(lines)


def _unresponsive_engines(result: dict) -> str:
    """Render SearXNG's unresponsive_engines entries as a compact string.

    Entries are either plain names ("bing") or [name, error] pairs.
    """
    entries = result.get("unresponsive_engines") or []
    names = []
    for entry in entries[:5]:
        if isinstance(entry, (list, tuple)) and entry:
            names.append(": ".join(str(part) for part in entry[:2]))
        else:
            names.append(str(entry))
    return "; ".join(names)


def _render_table(rows: list, max_rows: int = 8, max_chars: int = 1500) -> str:
    """Render list-of-lists table rows as a compact markdown table."""
    lines = []
    for i, row in enumerate(rows[:max_rows]):
        cells = [str(cell).replace("|", "\\|").replace("\n", " ")[:120] for cell in row]
        if not cells:
            continue
        lines.append("| " + " | ".join(cells) + " |")
        if i == 0:
            lines.append("|" + " --- |" * len(cells))
    out = "\n".join(lines)
    return out[:max_chars]


def _format_scrape_result(result: dict) -> str:
    lines = [f"## Scraped: {result.get('url', '')}", ""]
    if result.get("waf_challenge"):
        lines.append("**Scrape failed: unresolved WAF/CAPTCHA challenge.**")
    if isinstance(result.get("status"), int) and result["status"] >= 400:
        lines.append(f"**Target HTTP status: {result['status']}**")
    if result.get("title"):
        lines.append(f"**Title:** {result['title']}")
        lines.append("")
    body = result.get("markdown") or result.get("text") or ""
    if body:
        lines.append(body[:MCP_CONTENT_CHARS])
    tables = result.get("tables") or []
    if tables:
        lines.append(f"\n**Tables:** {len(tables)} table(s) extracted")
        # Inline the first few small tables — a count alone forces another
        # round-trip when the agent actually needs the data.
        for table in tables[:3]:
            rendered = _render_table(table.get("rows") or [])
            if rendered:
                lines.append("")
                lines.append(rendered)
    return "\n".join(lines)


def _format_combined_results(result: dict) -> str:
    query = result.get("query", "")
    results = result.get("results", [])
    lines = [f'## Search + Scrape Results for: "{query}"', ""]
    for i, r in enumerate(results, 1):
        title = r.get("title", "Untitled")
        url = r.get("url", "")
        lines.append(f"{i}. [{title}]({url})")
        content = r.get("content")
        if isinstance(content, dict):
            # extract mode -> markdown, fetch mode -> text/html
            body = content.get("markdown") or content.get("text") or ""
            if body:
                lines.append(f"   {body[:MCP_COMBINED_CHARS]}")
        elif r.get("scrape_error"):
            lines.append(f"   [scrape failed: {r['scrape_error']}]")
        lines.append("")
    return "\n".join(lines)


def _format_crawl_result(result: dict) -> str:
    pages = result.get("pages", [])
    lines = [f"## Crawl Results: {len(pages)} pages", ""]
    for p in pages[:20]:
        lines.append(f"- [{p.get('title', '')}]({p.get('url', '')})")
    if len(pages) > 20:
        lines.append(f"\n... and {len(pages) - 20} more pages")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
#  Streamable HTTP transport — session management
# ---------------------------------------------------------------------------

@dataclass
class Session:
    """Holds a live MCP session: transport, owner task, and activity tracking."""
    transport: StreamableHTTPServerTransport
    task: asyncio.Task
    last_seen: float  # time.monotonic() of the most recent request
    busy: int = 0  # in-flight request count; the idle sweep must not cancel these


_sessions: dict[str, Session] = {}
_cleanup_task: asyncio.Task | None = None
# Admitted-but-not-yet-registered sessions: counted so the cap check and the
# insert cannot be interleaved by another initialize request.
_pending_sessions = 0


async def _session_owner(transport: StreamableHTTPServerTransport, started: asyncio.Event) -> None:
    """Run one session's server loop and own its transport task group.

    ``transport.connect()`` enters an anyio task group, which must be exited by
    the same task that entered it. Request handlers therefore only call
    ``transport.handle_request()``; this task owns connect/terminate.
    """
    try:
        async with transport.connect() as (read_stream, write_stream):
            started.set()
            await server.run(read_stream, write_stream, server.create_initialization_options())
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("MCP session server task crashed")
    finally:
        started.set()


async def _sweep_sessions() -> None:
    """Close and remove sessions idle for longer than MCP_SESSION_TTL."""
    now = time.monotonic()
    expired = [sid for sid, s in _sessions.items() if not s.busy and now - s.last_seen > MCP_SESSION_TTL]
    for sid in expired:
        session = _sessions.pop(sid, None)
        if session is None:
            continue
        logger.info("MCP session expired after %ss idle: %s", MCP_SESSION_TTL, sid)
        await _close_session(session)


async def _close_session(session: Session) -> None:
    """Terminate the transport, then stop and reap its owner task."""
    try:
        await session.transport.terminate()
    except Exception:
        logger.debug("MCP transport terminate failed", exc_info=True)
    session.task.cancel()
    try:
        await asyncio.wait_for(session.task, timeout=5)
    except (TimeoutError, asyncio.CancelledError):
        pass
    except Exception:
        logger.debug("MCP session task ended with an error", exc_info=True)


def _is_initialize_request(body: bytes) -> bool:
    """True if a JSON-RPC body contains an initialize request.

    Sessions are only created for initialize requests — a non-initialize POST
    without a session ID is rejected before any transport/task is spawned, so
    broken or abusive clients cannot pile up orphan sessions until the TTL
    sweep.
    """
    try:
        payload = json.loads(body)
    except Exception:  # ValueError/TypeError, or RecursionError on deep nesting
        return False
    if isinstance(payload, list):  # JSON-RPC batch
        return any(isinstance(m, dict) and m.get("method") == "initialize" for m in payload)
    return isinstance(payload, dict) and payload.get("method") == "initialize"


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(max(MCP_SESSION_TTL / 2, 30))
        try:
            await _sweep_sessions()
        except Exception:
            logger.exception("Session sweep failed")


def _ensure_cleanup() -> None:
    """Start the background session-sweep task once."""
    global _cleanup_task
    if _cleanup_task is None or _cleanup_task.done():
        _cleanup_task = asyncio.create_task(_cleanup_loop())


async def _shutdown_sessions() -> None:
    """Close every live session and the shared HTTP client (lifespan shutdown)."""
    global _cleanup_task
    if _cleanup_task is not None:
        _cleanup_task.cancel()
        try:
            await _cleanup_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown best effort
            pass
        _cleanup_task = None
    for sid, session in list(_sessions.items()):
        _sessions.pop(sid, None)
        await _close_session(session)
    try:
        await _client.aclose()
    except Exception:
        pass


def _transport_security() -> TransportSecuritySettings | None:
    """DNS-rebinding protection for the loopback-exposed (default) deployment.

    Compose always sets MCP_PUBLIC_BIND_HOST, so a containerised server gets
    Host/Origin validation. Remote exposures (non-loopback bind) keep relying
    on the bearer token, because the public hostname is not knowable here.
    """
    bind = os.environ.get("MCP_PUBLIC_BIND_HOST", "").strip()
    if not bind or not _is_local_bind_host(bind):
        return None
    if MCP_ALLOWED_ORIGIN.strip() == "*":
        return None  # wildcard origins are incompatible with strict validation
    allowed_hosts = ["localhost:*", "127.0.0.1:*", "[::1]:*"]
    allowed_hosts += [host.strip() for host in MCP_ALLOWED_HOSTS.split(",") if host.strip()]
    allowed_origins = [
        "http://localhost:*", "https://localhost:*",
        "http://127.0.0.1:*", "https://127.0.0.1:*",
        "http://[::1]:*", "https://[::1]:*",
    ]
    if MCP_ALLOWED_ORIGIN.strip().lower() not in ("", "localhost"):
        allowed_origins += [origin.strip() for origin in MCP_ALLOWED_ORIGIN.split(",") if origin.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


async def _send_json(scope, send, status: int, body: dict, headers: list[tuple[bytes, bytes]] | None = None):
    """Send a plain JSON HTTP response (ASGI)."""
    payload = json.dumps(body).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), *(headers or [])],
    })
    await send({"type": "http.response.body", "body": payload})


async def _read_body_limited(receive) -> list[dict] | None:
    """Buffer a request body while enforcing the limit for chunked requests."""
    messages: list[dict] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            messages.append(message)
            return messages
        if message["type"] != "http.request":
            messages.append(message)
            continue
        size += len(message.get("body", b""))
        if size > MCP_MAX_BODY:
            return None
        messages.append(message)
        if not message.get("more_body", False):
            return messages


def _replay_body(messages: list[dict]):
    """Return an ASGI receive callable that replays a buffered body."""
    index = 0

    async def receive():
        nonlocal index
        if index < len(messages):
            message = messages[index]
            index += 1
            return message
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive


async def handle_mcp(scope, receive, send, body: bytes = b""):
    """ASGI handler for the single /mcp endpoint (POST, GET, DELETE).

    Uses the MCP Streamable HTTP transport (protocol version 2025-03-26+),
    which replaces the deprecated HTTP+SSE transport.
    """
    headers = _header_map(scope)
    method = scope.get("method", "POST")
    session_id = headers.get("mcp-session-id")

    if not session_id:
        # Per the MCP spec, the first request of a session must be initialize;
        # anything else without a session ID is rejected *before* spawning a
        # transport + server task (they would otherwise linger until the TTL
        # sweep). The POST body is buffered by the caller for exactly this.
        if method != "POST" or not _is_initialize_request(body):
            await _send_json(scope, send, 400, {"error": "Missing Mcp-Session-Id header — send an initialize request first"})
            return
        global _pending_sessions
        # Admission is synchronous: the slot is reserved before the first
        # await, so concurrent initialize requests cannot overshoot the cap
        # between the check and the insert.
        if MCP_MAX_SESSIONS > 0 and len(_sessions) + _pending_sessions >= MCP_MAX_SESSIONS:
            logger.warning("MCP session limit reached (%d) — rejecting initialize", MCP_MAX_SESSIONS)
            await _send_json(scope, send, 503, {"error": "session limit reached"})
            return
        _pending_sessions += 1
        transport = StreamableHTTPServerTransport(
            mcp_session_id=uuid.uuid4().hex,
            is_json_response_enabled=True,
            security_settings=_transport_security(),
        )
        started = asyncio.Event()
        task = asyncio.create_task(_session_owner(transport, started))
        status = 0
        response = bytearray()

        async def send_capturing(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message.get("status", 0))
            elif message["type"] == "http.response.body":
                response.extend(message.get("body", b""))
            await send(message)

        registered = False
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            # Handle the initialize request (this sends the response back via HTTP)
            await transport.handle_request(scope, receive, send_capturing)
            sid = transport.mcp_session_id or ""
            # A rejected initialize (bad headers, malformed params) must not
            # leave a live session behind: only register accepted responses.
            accepted = 0 < status < 400 and b'"error"' not in bytes(response[:4096])
            if sid and accepted:
                _sessions[sid] = Session(transport=transport, task=task, last_seen=time.monotonic())
                registered = True
                logger.info("MCP session created: %s", sid)
            else:
                logger.info("initialize rejected (status=%s) — no session registered", status)
        except BaseException:
            await _close_session(Session(transport=transport, task=task, last_seen=time.monotonic()))
            raise
        finally:
            _pending_sessions -= 1
        if not registered:
            await _close_session(Session(transport=transport, task=task, last_seen=time.monotonic()))
    else:
        session = _sessions.get(session_id)
        if session is None:
            await _send_json(scope, send, 404, {"error": "Session not found or expired"})
            return
        session.last_seen = time.monotonic()
        session.busy += 1
        try:
            await session.transport.handle_request(scope, receive, send)
        finally:
            session.busy -= 1
            if method == "DELETE":
                # The client ended the session (MCP spec: DELETE terminates it
                # and the transport 404s further requests) — free its task and
                # context now instead of waiting for the idle sweep, even if
                # the transport raised while handling the request.
                _sessions.pop(session_id, None)
                logger.info("MCP session terminated by client: %s", session_id)
                await _close_session(session)


async def handle_health(scope, receive, send):
    """Health check — returns bridge status and tool count.

    A "degraded" bridge (optional SearXNG transport down while the browser is
    up) is still usable for MCP: the bridge healthcheck deliberately gates on
    the browser transport, so a failed optional provider must not make MCP
    unhealthy. A bridge responding 200 but with the browser down is reported
    as 503.
    """
    try:
        resp = await _client.get(f"{BRIDGE_URL}/health", timeout=5.0)
        if resp.status_code == 200:
            data = resp.json()
            services = data.get("services") if isinstance(data.get("services"), dict) else {}
            browser = services.get("browser")
            if browser != "up":
                bridge_status = "down"
            elif data.get("status") == "ok":
                bridge_status = "up"
            elif data.get("status") == "degraded":
                bridge_status = "degraded"
            else:
                bridge_status = "down"
        else:
            bridge_status = f"down ({resp.status_code})"
    except Exception:
        bridge_status = "unreachable"
    status = 200 if bridge_status in ("up", "degraded") else 503
    await _send_json(scope, send, status, {"status": "ok" if status == 200 else "degraded", "bridge": bridge_status, "tools": len(TOOLS)})


# ---------------------------------------------------------------------------
#  CORS — allow browser-based MCP clients (llama.cpp web UI, etc.)
#  MCP_ALLOWED_ORIGIN is compared against the browser's Origin header, which
#  is always scheme + host + port — a bare hostname never matches. Use
#  "localhost" for loopback origins on any port, a comma-separated list of
#  exact origins, or "*" to reflect any origin (refused without MCP_API_KEY,
#  since loopback/podman clients bypass auth). Clients sending Authorization
#  trigger a preflight (OPTIONS), so the origin must be allowed even when the
#  API key is correct — CORS cannot be skipped for key-authenticated requests
#  because the preflight itself never carries the key.
# ---------------------------------------------------------------------------

_CORS_BASE_HEADERS = [
    (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
    (b"access-control-allow-headers", b"Content-Type, Accept, Authorization, Mcp-Session-Id, MCP-Protocol-Version"),
    (b"access-control-expose-headers", b"Mcp-Session-Id"),
    (b"access-control-max-age", b"86400"),
]


def _cors_origin(scope) -> str | None:
    """Return the request origin when it matches the configured CORS policy."""
    origin = _header_map(scope).get("origin", "")
    if not origin or not MCP_ALLOWED_ORIGIN:
        return None
    if MCP_ALLOWED_ORIGIN.lower() == "localhost":
        try:
            parsed = urlparse(origin)
        except ValueError:
            return None
        if parsed.scheme in {"http", "https"} and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
            return origin
        return None
    if MCP_ALLOWED_ORIGIN == "*":
        # Wildcard: reflect the request origin. Any website open in a browser
        # can then call this server, so only use it when MCP_API_KEY is set;
        # without a key, loopback and podman-forwarded clients bypass auth
        # entirely and a wildcard CORS policy would leave them unprotected.
        if not MCP_API_KEY:
            logger.warning(
                "MCP_ALLOWED_ORIGIN=* ignored: MCP_API_KEY is empty and "
                "loopback/podman clients bypass auth — set MCP_API_KEY first"
            )
            return None
        return origin
    allowed = {item.strip() for item in MCP_ALLOWED_ORIGIN.split(",")}
    return origin if origin in allowed else None


def _cors_headers(scope) -> list[tuple[bytes, bytes]]:
    headers = list(_CORS_BASE_HEADERS)
    origin = _cors_origin(scope)
    if origin:
        headers.insert(0, (b"access-control-allow-origin", origin.encode()))
    if MCP_ALLOWED_ORIGIN:
        # Negotiation depends on the request Origin, so caches must vary on it
        # even for responses that did not allow the origin — otherwise an
        # allowed response can be cached and reused for a disallowed one.
        headers.append((b"vary", b"Origin"))
    return headers


async def _send_cors_preflight(scope, send):
    await send({
        "type": "http.response.start",
        "status": 204,
        "headers": _cors_headers(scope),
    })
    await send({"type": "http.response.body", "body": b""})


def _wrap_send_with_cors(scope, send):
    """Wrap the ASGI send callable to inject CORS headers into response start."""
    original_send = send
    cors_added = False

    async def send_with_cors(message):
        nonlocal cors_added
        if message["type"] == "http.response.start" and not cors_added:
            headers = list(message.get("headers", []))
            # Add CORS headers if not already present
            existing = {k.decode().lower() for k, _ in headers}
            for k, v in _cors_headers(scope):
                if k.decode().lower() not in existing:
                    headers.append((k, v))
            message["headers"] = headers
            cors_added = True
        await original_send(message)

    return send_with_cors


# ---------------------------------------------------------------------------
#  ASGI app — minimal router (no Starlette dependency)
# ---------------------------------------------------------------------------

async def app(scope, receive, send):
    scope_type = scope.get("type", "http")
    if scope_type == "lifespan":
        # Raw ASGI app: acknowledge the lifespan handshake instead of sending
        # an HTTP response into a lifespan scope (which uvicorn treats as a
        # fatal "unsupported protocol" error).
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await _shutdown_sessions()
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope_type != "http":
        return
    path = scope.get("path", "")
    method = scope.get("method", "")
    rid = uuid.uuid4().hex[:8]
    client = scope.get("client")
    headers_in = _header_map(scope)

    # Handle CORS preflight
    if method == "OPTIONS":
        await _send_cors_preflight(scope, send)
        return

    # Wrap send to inject CORS headers into all responses
    send_with_cors = _wrap_send_with_cors(scope, send)

    if path == "/mcp" and method in ("POST", "GET", "DELETE"):
        _ensure_cleanup()
        if not _rate_limit_ok(scope):
            logger.warning("req=%s rate limited: %s %s from %s", rid, method, path, client)
            # Retry-After matches the fixed sliding window so clients back off
            # instead of hammering.
            await _send_json(
                scope,
                send_with_cors,
                429,
                {"error": "rate limit exceeded", "request_id": rid},
                headers=[(b"retry-after", b"60")],
            )
            return
        content_length = headers_in.get("content-length")
        if method == "POST" and content_length:
            # A malformed Content-Length must not 500 — treat it as absent and
            # let the streaming body limiter enforce the cap instead.
            try:
                declared_length = int(content_length)
            except ValueError:
                declared_length = 0
            if declared_length > MCP_MAX_BODY:
                await _send_json(scope, send_with_cors, 413, {"error": "request body too large", "request_id": rid})
                return
        if not _auth_ok(scope):
            logger.warning("req=%s unauthorized: %s %s from %s", rid, method, path, client)
            await _send_json(scope, send_with_cors, 401, {"error": "unauthorized", "request_id": rid})
            return
        if method == "POST":
            body_messages = await _read_body_limited(receive)
            if body_messages is None:
                await _send_json(scope, send_with_cors, 413, {"error": "request body too large", "request_id": rid})
                return
            # The buffered body is handed to handle_mcp for the initialize
            # gate, and replayed into the transport via a fresh receive.
            body = b"".join(m.get("body", b"") for m in body_messages if m.get("type") == "http.request")
            receive = _replay_body(body_messages)
        else:
            body = b""
        logger.info("req=%s %s %s from %s", rid, method, path, client)
        await handle_mcp(scope, receive, send_with_cors, body=body)
    elif path == "/health" and method == "GET":
        # Health stays unauthenticated (probes need it), but must not become an
        # unthrottled amplifier for bridge health checks. It has its own bucket
        # so probes cannot consume (or exhaust) the MCP call budget.
        if not _rate_limit_ok(scope, "health"):
            logger.warning("req=%s rate limited: GET /health from %s", rid, client)
            await _send_json(
                scope,
                send_with_cors,
                429,
                {"error": "rate limit exceeded", "request_id": rid},
                headers=[(b"retry-after", b"60")],
            )
            return
        await handle_health(scope, receive, send_with_cors)
    else:
        await _send_json(scope, send_with_cors, 404, {"error": "not found"})


if __name__ == "__main__":
    import uvicorn
    if not MCP_API_KEY and not _is_local_bind_host(MCP_LISTEN_HOST):
        raise RuntimeError(
            "Refusing to start keyless on a non-loopback MCP_LISTEN_HOST "
            f"({MCP_LISTEN_HOST}) — set MCP_API_KEY or bind loopback"
        )
    auth_mode = "open" if not MCP_API_KEY else f"bearer-token for untrusted sources (trusted: {', '.join(sorted(_trusted_cidrs()))})"
    logger.info("MCP server starting on %s:%d (auth: %s)", MCP_LISTEN_HOST, MCP_PORT, auth_mode)
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        level = "INFO"
    # The ASGI router logs /mcp requests itself through the redacting logger;
    # disable Uvicorn's duplicate access line.
    uvicorn.run(app, host=MCP_LISTEN_HOST, port=MCP_PORT, log_level=level.lower(), access_log=False)
