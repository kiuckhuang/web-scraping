"""FastAPI application — REST API for SearXNG search + stealth-browser scrape.

Endpoints:
  GET  /health              — check SearXNG + browser engine status
  GET  /search              — search the web (browser SERPs and SearXNG fallbacks)
  POST /scrape              — scrape a URL (HTTP fast path, escalating to Camoufox)
  POST /search_and_scrape   — search via SearXNG (with fallbacks), then scrape top results
  GET  /crawl               — crawl a whole site via the stealth browser
  GET  /web_search          — web search via the stealth browser (not SearXNG)
  GET  /jina_search         — search via Jina AI (optional, requires JINA_ENABLED)
  POST /jina_scrape         — scrape via Jina AI reader (optional, requires JINA_ENABLED)
  GET  /exa_search          — search via Exa (optional, requires EXA_ENABLED + EXA_API_KEY)
  POST /exa_scrape          — scrape via Exa contents (optional, requires EXA_ENABLED)
  GET  /ceramic_search      — search via Ceramic (optional, requires CERAMIC_ENABLED + CERAMIC_API_KEY)
  GET  /tinyfish_search     — search via TinyFish (optional, requires TINYFISH_ENABLED + TINYFISH_API_KEY)
  POST /tinyfish_scrape     — scrape via TinyFish fetch (optional, requires TINYFISH_ENABLED)

Optional Jina AI (s.jina.ai / r.jina.ai) transports act as LAST resorts when
enabled (JINA_ENABLED): search only after SearXNG/browser SERPs fail, scrape
only after the Camoufox browser cannot serve a page (WAF/anti-bot blocks).
Optional Exa (api.exa.ai) behaves the same when enabled (EXA_ENABLED) and
stages strictly AFTER the Jina fallbacks. Optional Ceramic (api.ceramic.ai,
search-only — no contents endpoint) stages strictly AFTER the Exa fallback.
Optional TinyFish (api.search/fetch.tinyfish.ai, FREE tier — search and fetch
only, never wallet-metered surfaces) stages strictly BEFORE the Jina fallbacks
when enabled (TINYFISH_ENABLED): free transports are consulted first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, Literal
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Path, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import ssrf
from .browser_client import (
    ENGINE,
    SessionLimitError,
    close_session as browser_close_session,
    crawl_site as browser_crawl,
    create_session as browser_create_session,
    health as browser_health,
    invalidate_disconnected_sessions,
    is_connected as browser_connected,
    list_sessions as browser_list_sessions,
    scrape as browser_scrape,
    search_web as browser_web_search,
    set_session_cookies as browser_set_session_cookies,
    set_session_invalidator,
    shutdown as browser_shutdown,
)
from .ceramic_client import (
    CERAMIC_API_KEY,
    CERAMIC_SEARCH_FALLBACK,
    CeramicError,
    search as ceramic_search,
    shutdown as ceramic_shutdown,
    status as ceramic_status,
)
from .exa_client import (
    EXA_API_KEY,
    EXA_SCRAPE_FALLBACK,
    EXA_SEARCH_FALLBACK,
    ExaError,
    scrape as exa_scrape,
    search as exa_search,
    shutdown as exa_shutdown,
    status as exa_status,
)
from .http_client import (
    Escalation as HttpFastpathEscalation,
    scrape as http_scrape,
)
from .jina_client import (
    JINA_API_KEY,
    JINA_SCRAPE_FALLBACK,
    JINA_SEARCH_FALLBACK,
    JinaError,
    scrape as jina_scrape,
    search as jina_search,
    shutdown as jina_shutdown,
    status as jina_status,
)
from .logging_utils import configure_logging
from .search_results import normalize_results
from .searxng_client import (
    health as searxng_health,
    search as searxng_search,
    shutdown as searxng_shutdown,
)
from .tinyfish_client import (
    TINYFISH_API_KEY,
    TINYFISH_SCRAPE_FALLBACK,
    TINYFISH_SEARCH_FALLBACK,
    TinyFishError,
    scrape as tinyfish_scrape,
    search as tinyfish_search,
    shutdown as tinyfish_shutdown,
    status as tinyfish_status,
)

logging.basicConfig(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)
configure_logging()

# Scrape cache: repeated scrapes of the same URL within the TTL skip the
# (slow) browser round-trip. Big win for AI agents that re-visit pages.
BRIDGE_CACHE_TTL = float(os.environ.get("BRIDGE_CACHE_TTL", "300"))
BRIDGE_CACHE_MAX = int(os.environ.get("BRIDGE_CACHE_MAX", "100"))
BRIDGE_CACHE_MAX_BYTES = int(os.environ.get("BRIDGE_CACHE_MAX_BYTES", str(25 * 1024 * 1024)))

# Search chain — SearXNG's httpx-based engine scraping is routinely
# bot-challenged into returning zero results, while the stealth browser's
# real-SERP scraping gets through. SEARCH_PRIMARY picks which transport is
# queried first:
#   "browser" (default) — browser SERPs (google → ddg → ddg-lite) first, then SearXNG
#   "searxng"           — SearXNG merge, then bing, then browser SERPs
# The bing stage still exists but is off by default (SEARCH_FALLBACK_BING=false)
# and only reachable in "searxng"-primary mode: its result quality proved useless.
def _env_flag(name: str, default: str = "true") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("", "0", "false", "no", "off")


def _env_engines(name: str, default: str) -> tuple[str, ...]:
    """Comma-separated browser SERP engine order ("google,duckduckgo,...")."""
    raw = os.environ.get(name, default)
    engines = tuple(e.strip() for e in raw.split(",") if e.strip())
    return engines or tuple(default.split(","))


SEARCH_PRIMARY = os.environ.get("SEARCH_PRIMARY", "browser").strip().lower()
SEARXNG_ENABLED = _env_flag("SEARXNG_ENABLED", "false")
SEARCH_FALLBACK_BING = _env_flag("SEARCH_FALLBACK_BING", "false")
SEARCH_FALLBACK_BROWSER = _env_flag("SEARCH_FALLBACK_BROWSER")
BROWSER_SEARCH_ENGINES: tuple[str, ...] = _env_engines("BROWSER_SEARCH_ENGINES", "google,duckduckgo,duckduckgo lite")

# HTTP fast path — static pages are fetched directly with a Chrome-shaped TLS
# stack (curl_cffi) instead of a Camoufox context: orders of magnitude faster,
# and the shaped JA3/JA4 handshake passes TLS-fingerprint gates. WAF
# challenges, JS-rendered shells and HTTP errors escalate to the browser.
HTTP_FASTPATH_ENABLED = _env_flag("HTTP_FASTPATH")
SEARCH_MAX_SECONDS = float(os.environ.get("SEARCH_MAX_SECONDS", "75"))
SCRAPE_MAX_SECONDS = float(os.environ.get("SCRAPE_MAX_SECONDS", "90"))
COMBINED_MAX_SECONDS = float(os.environ.get("COMBINED_MAX_SECONDS", "110"))
SEARCH_STAGE_SECONDS = float(os.environ.get("SEARCH_STAGE_SECONDS", "20"))
SEARCH_CACHE_TTL = float(os.environ.get("SEARCH_CACHE_TTL", "60"))
SEARCH_CACHE_MAX = max(0, int(os.environ.get("SEARCH_CACHE_MAX", "100")))
_search_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}

# Absolute monotonic deadline for the request currently being served, set by
# OperationDeadline. Nested stages share it so their own budgets cannot
# outlive the outer HTTP budget (e.g. search 75s + scrape 90s inside a 110s
# /search_and_scrape).
_request_deadline: ContextVar[float | None] = ContextVar("bridge_request_deadline", default=None)


def _remaining(default: float) -> float:
    """Clamp a stage budget to the remaining request time (min 50ms)."""
    deadline = _request_deadline.get()
    if deadline is None:
        return default
    return max(0.05, min(default, deadline - time.monotonic()))


class OperationDeadline:
    """Pure ASGI deadline: cancellation also stops downstream handler tasks."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        budget = COMBINED_MAX_SECONDS if path == "/search_and_scrape" else (
            SEARCH_MAX_SECONDS if path in (
                "/search", "/web_search", "/jina_search", "/exa_search", "/ceramic_search", "/tinyfish_search",
            )
            else SCRAPE_MAX_SECONDS
        )
        if path == "/crawl":
            from .browser_client import CRAWL_MAX_SECONDS
            budget = CRAWL_MAX_SECONDS + 2 if CRAWL_MAX_SECONDS > 0 else None
        deadline = None if budget is None else time.monotonic() + budget
        deadline_token = _request_deadline.set(deadline)
        started = False

        async def tracked_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            async with asyncio.timeout(budget):
                await self.app(scope, receive, tracked_send)
        except TimeoutError:
            if not started:
                from fastapi.responses import JSONResponse
                await JSONResponse(status_code=504, content={"detail": "Operation deadline exceeded"})(scope, receive, send)
        finally:
            _request_deadline.reset(deadline_token)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Bridge starting up")
    if JINA_SEARCH_FALLBACK or JINA_SCRAPE_FALLBACK:
        logger.info(
            "Jina AI last-resort fallbacks enabled (key: %s) — search: %s, scrape: %s",
            "set" if JINA_API_KEY else "UNSET (search disabled, r.jina.ai anonymous 20 RPM)",
            JINA_SEARCH_FALLBACK,
            JINA_SCRAPE_FALLBACK,
        )
    if EXA_SEARCH_FALLBACK or EXA_SCRAPE_FALLBACK:
        logger.info(
            "Exa last-resort fallbacks enabled (key: %s) — search: %s, scrape: %s (stage after Jina)",
            "set" if EXA_API_KEY else "UNSET (every call fails 401 — set EXA_API_KEY)",
            EXA_SEARCH_FALLBACK,
            EXA_SCRAPE_FALLBACK,
        )
    if CERAMIC_SEARCH_FALLBACK:
        logger.info(
            "Ceramic last-resort search fallback enabled (key: %s) (stage after Exa)",
            "set" if CERAMIC_API_KEY else "UNSET (every call fails 401 — set CERAMIC_API_KEY)",
        )
    if TINYFISH_SEARCH_FALLBACK or TINYFISH_SCRAPE_FALLBACK:
        logger.info(
            "TinyFish free-tier fallbacks enabled (key: %s) — search: %s, fetch: %s (stage before Jina)",
            "set" if TINYFISH_API_KEY else "UNSET (every call fails 401 — set TINYFISH_API_KEY)",
            TINYFISH_SEARCH_FALLBACK,
            TINYFISH_SCRAPE_FALLBACK,
        )
    yield
    logger.info("Bridge shutting down — closing SearXNG/browser/TinyFish/Jina/Exa/Ceramic sessions")
    await searxng_shutdown()
    await browser_shutdown()
    await tinyfish_shutdown()
    await jina_shutdown()
    await exa_shutdown()
    await ceramic_shutdown()


app = FastAPI(
    title="Web Scrape Bridge",
    description="SearXNG search + Camoufox stealth scrape — a self-hosted alternative to Exa",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(OperationDeadline)


@app.middleware("http")
async def request_id_middleware(request, call_next):
    """Tag every request with a short request ID and log it.

    The ID is echoed back via the X-Request-ID header so a failing agent call
    can be correlated across bridge/browser/SearXNG logs. A client-supplied
    ID is honored only if it is short and printable — it goes back in a
    response header and into log lines, so it must not be attack surface.
    """
    supplied = request.headers.get("X-Request-ID") or ""
    rid = supplied if _REQUEST_ID_RE.fullmatch(supplied) else uuid.uuid4().hex[:8]
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    if request.url.path != "/health":  # keep healthchecks out of the logs
        logger.info("req=%s %s %s -> %s", rid, request.method, request.url.path, response.status_code)
    return response


# Client-supplied request IDs: 1-64 chars of [A-Za-z0-9._-]; anything else
# (oversized, whitespace, control characters) is replaced with a fresh ID.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


@app.middleware("http")
async def reject_foreign_origin(request, call_next):
    """Loopback-only API: reject requests originating from another website.

    Compose publishes the bridge on 127.0.0.1, so any website the host visits
    can reach it. CORS would block *reading* such responses, but not
    *executing* simple requests (form submits, no-cors fetches). Browsers send
    an Origin header on cross-origin fetch/XHR (including no-cors) and on POST
    form submissions — an Origin whose host is not loopback is therefore a
    cross-site request and is rejected. Non-browser clients (curl, the MCP
    server, scripts) send no Origin and are unaffected; a local web UI on
    loopback sends a loopback Origin and stays allowed.

    Secondary check: subresource embeds (``<img>``/``<script>``) carry no
    Origin but announce themselves via Sec-Fetch-Dest — reject those too so a
    page cannot silently trigger GET endpoints (e.g. /crawl) either.
    """
    origin = request.headers.get("origin")
    if origin:
        try:
            host = urlparse(origin).hostname or ""
        except ValueError:
            host = ""
        if host not in ("localhost", "127.0.0.1", "::1"):
            # Return, do not raise: HTTPException from an outer middleware
            # would bypass FastAPI's exception handlers and escape the ASGI
            # stack as an unhandled server error.
            return JSONResponse(
                status_code=403,
                content={"detail": "Cross-origin requests are rejected — this API is loopback-only"},
            )
    if request.headers.get("sec-fetch-dest", "").lower() in ("image", "script", "css"):
        return JSONResponse(
            status_code=403,
            content={"detail": "Subresource embeds are rejected — this API is loopback-only"},
        )
    return await call_next(request)


# ---------------------------------------------------------------------------
#  Models
# ---------------------------------------------------------------------------

_SESSION_NAME_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"


class ScrapeRequest(BaseModel):
    url: str = Field(..., max_length=8192, description="URL to scrape")
    mode: Literal["extract", "fetch"] = Field("extract", description='"extract" for clean markdown, "fetch" for raw HTML')
    session: str | None = Field(None, max_length=64, pattern=_SESSION_NAME_PATTERN, description="Named session for login persistence (create via POST /sessions)")


class SearchAndScrapeRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000, description="Search query")
    categories: str | None = Field(None, description="Comma-separated SearXNG categories")
    language: str = Field("en")
    max_results: int = Field(5, ge=1, le=50, description="How many results to scrape (default 5)")
    scrape_mode: Literal["extract", "fetch"] = Field("extract", description='"extract" or "fetch"')
    session: str | None = Field(None, max_length=64, pattern=_SESSION_NAME_PATTERN, description="Named session for login persistence")


class SessionRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, pattern=_SESSION_NAME_PATTERN, description="Session name")


class SessionCookie(BaseModel):
    """Playwright cookie shape (url, or domain + path)."""
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=256)
    value: str = Field("", max_length=8192)
    url: str | None = Field(None, max_length=8192)
    domain: str | None = Field(None, max_length=255)
    path: str | None = Field(None, max_length=4096)
    expires: float | None = None
    http_only: bool | None = Field(None, alias="httpOnly")
    secure: bool | None = None
    same_site: Literal["Strict", "Lax", "None"] | None = Field(None, alias="sameSite")


class SessionCookiesRequest(BaseModel):
    cookies: list[SessionCookie] = Field(..., min_length=1, max_length=100)


# ---------------------------------------------------------------------------
#  URL validation — block private/internal networks (SSRF protection)
#  (core logic lives in bridge.bridge.ssrf, shared with the browser guard)
# ---------------------------------------------------------------------------

def _validate_public_url(url: str) -> str:
    """Reject URLs pointing to private/internal networks.

    Raises HTTPException(403) for SSRF attempts, HTTPException(400) for
    malformed URLs. Blocking DNS resolution runs in a worker thread via
    asyncio.to_thread at the call sites — a slow resolver must not stall
    the event loop.
    """
    try:
        return ssrf.validate_public_url(url)
    except ssrf.UrlBlockedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except ValueError as exc:  # defense in depth: never 500 on a malformed URL
        raise HTTPException(status_code=400, detail="Malformed URL") from exc


def _is_public_url(url: str) -> bool:
    """True if the URL is allowed to be scraped (public http/https only)."""
    try:
        ssrf.validate_public_url(url)
        return True
    except (ssrf.UrlBlockedError, ValueError):
        return False


# ---------------------------------------------------------------------------
#  Scrape cache — TTL + size-bounded, keyed by (url, mode)
# ---------------------------------------------------------------------------

_cache: dict[tuple, tuple[float, dict[str, Any], int]] = {}
_cache_bytes = 0


def _cache_key(url: str, mode: str, session: str | None, transport: str | None) -> tuple:
    """Cache key; provider-specific callers add the transport namespace.

    Generic /scrape and /search_and_scrape entries deliberately share a key so
    a page fetched by any transport can be reused. Explicit /jina_scrape and
    /exa_scrape calls use their own namespace: their contract is that the named
    provider served the request, so they must not consume browser/fast-path or
    other-provider entries (and vice versa).
    """
    key: tuple = (url, mode, session or "")
    if transport:
        key += (transport,)
    return key


async def _cache_get(
    url: str, mode: str, session: str | None = None, transport: str | None = None,
) -> dict[str, Any] | None:
    global _cache_bytes
    if session:
        invalidate_disconnected_sessions()
    key = _cache_key(url, mode, session, transport)
    item = _cache.get(key)
    if item is None:
        return None
    if time.monotonic() - item[0] > BRIDGE_CACHE_TTL:
        _cache.pop(key, None)
        _cache_bytes -= item[2]
        return None
    logger.info("Cache hit: %s (mode=%s, session=%s)", url, mode, session or "-")
    # Hand out a copy: nested lists (tables, results) are otherwise shared
    # with the cache, and a future handler-side mutation would corrupt it.
    return deepcopy(item[1])


def _cache_set(
    url: str, mode: str, value: dict[str, Any], session: str | None = None, transport: str | None = None,
) -> None:
    global _cache_bytes
    size = len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    if size > BRIDGE_CACHE_MAX_BYTES or BRIDGE_CACHE_MAX <= 0 or BRIDGE_CACHE_TTL <= 0:
        return
    key = _cache_key(url, mode, session, transport)
    existing = _cache.pop(key, None)
    if existing is not None:
        _cache_bytes -= existing[2]
    while _cache and (
        len(_cache) >= BRIDGE_CACHE_MAX or _cache_bytes + size > BRIDGE_CACHE_MAX_BYTES
    ):
        oldest = min(_cache, key=lambda k: _cache[k][0])
        _cache_bytes -= _cache.pop(oldest)[2]
    _cache[key] = (time.monotonic(), deepcopy(value), size)
    _cache_bytes += size


def _cache_invalidate_session(session: str | None) -> None:
    """None invalidates all named-session entries after a browser reset."""
    global _cache_bytes
    for key in list(_cache):
        if key[2] and (session is None or key[2] == session):
            _cache_bytes -= _cache.pop(key)[2]


set_session_invalidator(_cache_invalidate_session)


def _cacheable(content: dict[str, Any]) -> bool:
    """WAF challenges and HTTP error pages must not be cached: a challenge can
    clear on retry and an error may be transient — serve them once, uncached."""
    if content.get("waf_challenge"):
        return False
    status = content.get("status")
    return not (isinstance(status, int) and status >= 400)


# ---------------------------------------------------------------------------
#  Health
# ---------------------------------------------------------------------------

@app.get("/health")
async def health_check() -> dict[str, Any]:
    """Check the status of SearXNG and the configured browser engine."""
    if SEARXNG_ENABLED:
        searxng_ok, browser_ok = await asyncio.gather(searxng_health(), browser_health())
    else:
        searxng_ok, browser_ok = True, await browser_health()
    return {
        "status": "ok" if searxng_ok and browser_ok else "degraded",
        "engine": ENGINE,
        "services": {
            "searxng": ("up" if searxng_ok else "down") if SEARXNG_ENABLED else "off",
            "browser": "up" if browser_ok else "down",
            # Informational only — the optional Jina fallback never degrades
            # the stack ("off" | "anonymous" | "ready").
            "jina": jina_status(),
            # Same for the optional Exa fallback ("off" | "unconfigured" | "ready").
            "exa": exa_status(),
            # Same for the optional Ceramic search-only fallback ("off" | "unconfigured" | "ready").
            "ceramic": ceramic_status(),
            # Same for the optional TinyFish free-tier fallbacks ("off" | "unconfigured" | "ready").
            "tinyfish": tinyfish_status(),
        },
    }


# ---------------------------------------------------------------------------
#  Search (SearXNG merge and/or stealth-browser SERPs — order via SEARCH_PRIMARY)
# ---------------------------------------------------------------------------

def _fallback_allowed(categories: str | None, pageno: int, query: str) -> bool:
    """The browser-SERP / bing stages apply to plain first-page general
    web searches only.

    - categories must be unset or exclusively "general" (browser SERPs are web
      searches — they cannot serve images/news/it categories).
    - only page 1 (browser SERPs fetch page 1; deeper pages stay SearXNG-only).
    - an explicit "!bang" in the query means the caller is directing engines
      themselves — never second-guess that.
    """
    # SearXNG bangs may appear anywhere in the query ("laptop !ddg"), not only
    # at the start — scan tokens so disabled-SearXNG deployments still fail
    # explicitly instead of silently dropping bang semantics.
    if any(token.startswith("!") for token in query.split()) or pageno != 1:
        return False
    if not categories:
        return True
    return [c.strip().lower() for c in categories.split(",")] == ["general"]


async def _stage_searxng(
    q: str, *, categories: str | None, language: str, pageno: int,
    time_range: str | None, safesearch: int, max_results: int,
) -> dict[str, Any] | None:
    """SearXNG merged search. Returns the response — possibly with zero
    results (so its unresponsive_engines stay available to later stages);
    None only when SearXNG itself failed."""
    try:
        return await asyncio.wait_for(searxng_search(
            q,
            categories=categories,
            language=language,
            pageno=pageno,
            time_range=time_range,
            safesearch=safesearch,
            max_results=max_results,
        ), timeout=SEARCH_STAGE_SECONDS)
    except Exception as exc:
        logger.warning("SearXNG search failed for %r: %s", q, exc)
        return None


async def _stage_bing(
    q: str, *, categories: str | None, language: str, safesearch: int, max_results: int,
    unresponsive: list,
) -> dict[str, Any] | None:
    """SearXNG bing stage: force an inline "!bing" bang for this query only.

    The shipped settings template keeps bing registered but disabled for
    category searches, so the bang can select it without polluting normal
    results. None on error/empty.
    """
    try:
        bing = await asyncio.wait_for(searxng_search(
            f"!bing {q}",
            categories=categories,
            language=language,
            safesearch=safesearch,
            max_results=max_results,
        ), timeout=SEARCH_STAGE_SECONDS)
        if bing.get("results"):
            bing["query"] = q
            bing["fallback"] = "bing"
            # Surface the *primary* merge's unresponsive engines — that is
            # the gap the client needs to know about, not the bing query's.
            bing["unresponsive_engines"] = unresponsive
            logger.info("Search fallback served %d results via bing for %r", len(bing["results"]), q)
            return bing
    except Exception as exc:
        logger.warning("Bing fallback failed for %r: %s", q, exc)
    return None


async def _stage_browser(
    q: str, *, max_results: int, unresponsive: list, language: str = "en",
    time_range: str | None = None, safesearch: int = 0,
) -> dict[str, Any] | None:
    """Stealth-browser stage: scrape real SERPs (engine order via
    BROWSER_SEARCH_ENGINES). Results are normalized to the SearXNG shape."""
    try:
        filters = {}
        if language != "en" or time_range or safesearch:
            filters = {"language": language, "time_range": time_range, "safesearch": safesearch}
        web = await asyncio.wait_for(
            browser_web_search(q, count=max_results, engines=BROWSER_SEARCH_ENGINES, **filters),
            timeout=SEARCH_STAGE_SECONDS,
        )
        results = [
            {
                "title": r.get("title", "Untitled"),
                "url": r.get("url", ""),
                "content": (r.get("snippet") or "").strip(),
                "engine": web.get("engine", "browser"),
            }
            for r in normalize_results(web.get("results", []), max_results)
            if r.get("url")
        ]
        if results:
            logger.info("Search fallback served %d results via browser:%s for %r", len(results), web.get("engine"), q)
        else:
            logger.info("Browser search returned no results for %r (engine=%s)", q, web.get("engine"))
        # A healthy-but-empty SERP is still a response: return it (the caller
        # keeps trying other providers, then serves the empty result instead
        # of a misleading 502 when nothing better is available).
        served = {
            "query": q,
            "number_of_results": len(results),
            "results": results[:max_results],
            "unresponsive_engines": unresponsive,
        }
        if results:
            served["fallback"] = f"browser:{web.get('engine')}"
        return served
    except Exception as exc:
        logger.warning("Browser search fallback failed for %r: %s", q, exc)
    return None


async def _stage_tinyfish(q: str, *, max_results: int, unresponsive: list) -> dict[str, Any] | None:
    """TinyFish stage (api.search.tinyfish.ai) — the FREE-tier cloud fallback:
    consulted after every self-hosted stage failed but BEFORE the paid Jina/
    Exa/Ceramic fallbacks (free transports are tried before paid ones).
    Results are normalized to the SearXNG shape; search returns snippets only,
    so there is no server-side page channel to reuse.
    """
    try:
        served = await asyncio.wait_for(tinyfish_search(q, max_results=max_results), timeout=SEARCH_STAGE_SECONDS)
    except Exception as exc:
        logger.warning("TinyFish search fallback failed for %r: %s", q, exc)
        return None
    if served.get("results"):
        served["fallback"] = "tinyfish"
        served["unresponsive_engines"] = unresponsive
        logger.info("Search fallback served %d results via tinyfish for %r", len(served["results"]), q)
        return served
    return None


async def _stage_jina(q: str, *, max_results: int, unresponsive: list) -> dict[str, Any] | None:
    """Jina AI stage (s.jina.ai) — the LAST resort: only consulted after
    SearXNG and the browser SERPs both failed. Results are normalized to the
    SearXNG shape; the full page reads Jina performed server-side ride along
    under "jina_pages" for /search_and_scrape to reuse (stripped by /search).
    """
    try:
        served = await asyncio.wait_for(jina_search(q, max_results=max_results), timeout=SEARCH_STAGE_SECONDS)
    except Exception as exc:
        logger.warning("Jina search fallback failed for %r: %s", q, exc)
        return None
    if served.get("results"):
        served["fallback"] = "jina"
        served["unresponsive_engines"] = unresponsive
        logger.info("Search fallback served %d results via jina for %r", len(served["results"]), q)
        return served
    return None


async def _stage_exa(q: str, *, max_results: int, unresponsive: list) -> dict[str, Any] | None:
    """Exa stage (api.exa.ai /search) — fires only after every self-hosted
    stage AND the Jina fallback returned nothing (or Jina is disabled).
    Results are normalized to the SearXNG shape; the page texts Exa fetched
    server-side ride along under "exa_pages" for /search_and_scrape to reuse
    (stripped by /search).
    """
    try:
        served = await asyncio.wait_for(exa_search(q, max_results=max_results), timeout=SEARCH_STAGE_SECONDS)
    except Exception as exc:
        logger.warning("Exa search fallback failed for %r: %s", q, exc)
        return None
    if served.get("results"):
        served["fallback"] = "exa"
        served["unresponsive_engines"] = unresponsive
        logger.info("Search fallback served %d results via exa for %r", len(served["results"]), q)
        return served
    return None


async def _stage_ceramic(q: str, *, max_results: int, unresponsive: list) -> dict[str, Any] | None:
    """Ceramic stage (api.ceramic.ai /search) — fires only after every
    self-hosted stage AND the Jina and Exa fallbacks returned nothing (or are
    disabled). Search-only transport: Ceramic has no contents endpoint.
    """
    try:
        served = await asyncio.wait_for(ceramic_search(q, max_results=max_results), timeout=SEARCH_STAGE_SECONDS)
    except Exception as exc:
        logger.warning("Ceramic search fallback failed for %r: %s", q, exc)
        return None
    if served.get("results"):
        served["fallback"] = "ceramic"
        served["unresponsive_engines"] = unresponsive
        logger.info("Search fallback served %d results via ceramic for %r", len(served["results"]), q)
        return served
    return None


async def _search_with_fallbacks(
    q: str, *, categories: str | None, language: str, pageno: int,
    time_range: str | None, safesearch: int, max_results: int,
) -> dict[str, Any]:
    key = (q, categories, language, pageno, time_range, safesearch, max_results, SEARXNG_ENABLED)
    hit = _search_cache.get(key)
    if hit and time.monotonic() - hit[0] < SEARCH_CACHE_TTL:
        return {**deepcopy(hit[1]), "cached": True}
    try:
        async with asyncio.timeout(_remaining(SEARCH_MAX_SECONDS)):
            result = await _run_search_chain(q, categories=categories, language=language, pageno=pageno,
                                             time_range=time_range, safesearch=safesearch, max_results=max_results)
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Search deadline exceeded") from None
    if result.get("results") and SEARCH_CACHE_TTL > 0 and SEARCH_CACHE_MAX > 0:
        if len(_search_cache) >= SEARCH_CACHE_MAX:
            _search_cache.pop(min(_search_cache, key=lambda k: _search_cache[k][0]))
        # Keep full page channels out of the cache: they are large and session-sensitive.
        cached = {k: v for k, v in result.items() if k not in ("jina_pages", "exa_pages")}
        _search_cache[key] = (time.monotonic(), deepcopy(cached))
    return result


async def _run_search_chain(
    q: str,
    *,
    categories: str | None,
    language: str,
    pageno: int,
    time_range: str | None,
    safesearch: int,
    max_results: int,
) -> dict[str, Any]:
    """Search with graceful degradation across transports.

    Stage order (SEARCH_PRIMARY):
      "searxng" — SearXNG merge → SearXNG "!bing" → Camoufox SERPs → TinyFish → Jina → Exa → Ceramic
      "browser" — Camoufox SERPs → SearXNG merge → TinyFish → Jina → Exa → Ceramic
    Each stage runs only if the previous one returned zero results; stage
    errors are logged and skipped. A response served by a non-primary stage
    carries a "fallback" field ("bing" / "browser:google" / "tinyfish" /
    "jina" / "exa" / "ceramic"). TinyFish (api.search.tinyfish.ai) is the
    FREE-tier cloud fallback — TINYFISH_SEARCH_FALLBACK stages it before the
    paid providers (free transports are tried first). Jina (s.jina.ai) is the
    paid cloud LAST resort — JINA_SEARCH_FALLBACK appends it after every
    self-hosted stage, never before. Exa (api.exa.ai) is the same kind of
    opt-in fallback and stages strictly after Jina (EXA_SEARCH_FALLBACK).
    Ceramic (api.ceramic.ai, search-only) stages strictly after Exa
    (CERAMIC_SEARCH_FALLBACK).
    """
    if not SEARXNG_ENABLED and not _fallback_allowed(categories, pageno, q):
        raise HTTPException(
            status_code=400,
            detail="Specialized/mixed categories, pagination and !bang searches require SEARXNG_ENABLED=true",
        )
    if not SEARXNG_ENABLED:
        stage_names = ["browser"] if SEARCH_FALLBACK_BROWSER else []
    elif SEARCH_PRIMARY == "browser":
        stage_names = (["browser"] if SEARCH_FALLBACK_BROWSER else []) + ["searxng"]
    else:
        stage_names = (
            ["searxng"]
            + (["bing"] if SEARCH_FALLBACK_BING else [])
            + (["browser"] if SEARCH_FALLBACK_BROWSER else [])
        )
    if TINYFISH_SEARCH_FALLBACK:
        stage_names.append("tinyfish")
    if JINA_SEARCH_FALLBACK:
        stage_names.append("jina")
    if EXA_SEARCH_FALLBACK:
        stage_names.append("exa")
    if CERAMIC_SEARCH_FALLBACK:
        stage_names.append("ceramic")

    searxng_result: dict[str, Any] | None = None
    empty_result: tuple[str, dict[str, Any]] | None = None
    attempts: list[dict[str, Any]] = []

    def finish(result: dict[str, Any], stage: str) -> dict[str, Any]:
        provider = result.get("fallback") or stage
        fallback_used = bool(result.get("results")) and any(
            a["provider"] != stage and a["status"] != "skipped" for a in attempts
        )
        result.update(
            provider=provider,
            fallback_used=fallback_used,
            attempts=attempts,
            filters_applied={"categories": categories, "language": language, "pageno": pageno,
                             "time_range": time_range, "safesearch": safesearch},
        )
        if fallback_used:
            result["fallback"] = provider
        else:
            result.pop("fallback", None)
        return result

    for stage in stage_names:
        stage_started = time.monotonic()
        if stage == "searxng":
            searxng_result = await _stage_searxng(
                q, categories=categories, language=language, pageno=pageno,
                time_range=time_range, safesearch=safesearch, max_results=max_results,
            )
            attempts.append({"provider": stage, "status": "ok" if searxng_result and searxng_result.get("results")
                             else "empty" if searxng_result is not None else "error",
                             "seconds": round(time.monotonic() - stage_started, 3),
                             "unresponsive_engines": (searxng_result or {}).get("unresponsive_engines", [])})
            if searxng_result is not None and searxng_result.get("results"):
                return finish(searxng_result, stage)
        elif stage in ("bing", "browser", "tinyfish", "jina", "exa", "ceramic"):
            # All fallback stages are page-1 general-web searches — gated.
            if not _fallback_allowed(categories, pageno, q):
                attempts.append({"provider": stage, "status": "skipped", "reason": "unsupported category, page or bang"})
                continue
            if stage in ("tinyfish", "jina", "exa", "ceramic") and (language != "en" or time_range or safesearch):
                attempts.append({"provider": stage, "status": "skipped", "reason": "unsupported filters"})
                continue
            if stage == "bing" and time_range:
                attempts.append({"provider": stage, "status": "skipped", "reason": "unsupported filters"})
                continue
            # In searxng-primary mode the merge ran first; surface its gap.
            unresponsive = (searxng_result or {}).get("unresponsive_engines", [])
            if stage == "bing":
                served = await _stage_bing(
                    q, categories=categories, language=language, safesearch=safesearch,
                    max_results=max_results, unresponsive=unresponsive,
                )
            elif stage == "browser":
                served = await _stage_browser(q, max_results=max_results, unresponsive=unresponsive,
                                              language=language, time_range=time_range, safesearch=safesearch)
            elif stage == "tinyfish":
                served = await _stage_tinyfish(q, max_results=max_results, unresponsive=unresponsive)
            elif stage == "jina":
                served = await _stage_jina(q, max_results=max_results, unresponsive=unresponsive)
            elif stage == "exa":
                served = await _stage_exa(q, max_results=max_results, unresponsive=unresponsive)
            else:
                served = await _stage_ceramic(q, max_results=max_results, unresponsive=unresponsive)
            attempts.append({
                "provider": stage,
                "status": "ok" if served and served.get("results") else "empty" if served is not None else "unavailable",
                "seconds": round(time.monotonic() - stage_started, 3),
            })
            if served is not None:
                if served.get("results"):
                    return finish(served, stage)
                # Healthy but empty: remember it and let the remaining
                # providers try, so an empty 200 is still possible.
                empty_result = (stage, served)

    if searxng_result is not None:
        return finish(searxng_result, "searxng")
    if empty_result is not None:
        empty_stage, empty_served = empty_result
        return finish(empty_served, empty_stage)
    raise HTTPException(
        status_code=502,
        detail=f"All search stages failed (stages tried: {', '.join(stage_names) or 'none enabled'})",
    )


@app.get("/search")
async def search(
    q: str = Query(..., min_length=1, max_length=1000, description="Search query"),
    categories: str | None = Query(None),
    language: str = Query("en"),
    pageno: int = Query(1, ge=1),
    time_range: Literal["day", "week", "month", "year"] | None = Query(None, description="Time range: day, week, month, year"),
    safesearch: int = Query(0, ge=0, le=2),
    max_results: int = Query(10, ge=1, le=50),
) -> dict[str, Any]:
    """Search the web, degrading across transports (SEARCH_PRIMARY): SearXNG
    merge and stealth-browser SERPs (google/duckduckgo/duckduckgo lite) in the
    configured order; the non-primary transport serves as the fallback,
    TinyFish (api.search.tinyfish.ai, free tier) the optional fallback after
    the self-hosted transports, Jina AI (s.jina.ai) the optional last resort,
    Exa (api.exa.ai) the optional fallback after it, and Ceramic
    (api.ceramic.ai) the optional search-only fallback after Exa."""
    result = await _search_with_fallbacks(
        q,
        categories=categories,
        language=language,
        pageno=pageno,
        time_range=time_range,
        safesearch=safesearch,
        max_results=max_results,
    )
    # Internal channel: the full page reads Jina/Exa performed server-side are
    # meant for /search_and_scrape's reuse — a plain search response must not
    # carry several pages of markdown per result.
    result.pop("jina_pages", None)
    result.pop("exa_pages", None)
    return result


# ---------------------------------------------------------------------------
#  Scrape (HTTP fast path, escalating to the stealth browser)
# ---------------------------------------------------------------------------

async def _scrape_with_transports(url: str, *, mode: str, session: str | None) -> dict[str, Any]:
    try:
        async with asyncio.timeout(_remaining(SCRAPE_MAX_SECONDS)):
            return await _run_scrape_transports(url, mode=mode, session=session)
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Scrape deadline exceeded") from None


async def _run_scrape_transports(url: str, *, mode: str, session: str | None) -> dict[str, Any]:
    """Scrape through the cheapest transport that can serve the page.

    The HTTP fast path (curl_cffi, Chrome-shaped TLS) serves static pages in
    one round-trip; WAF challenges, JS-rendered shells and HTTP errors
    escalate to the stealth browser, which renders JS and waits challenges
    out. Named sessions skip the fast path entirely: login persistence lives
    in the browser's long-lived cookie contexts — the HTTP path is cookieless.
    When the browser itself cannot serve the page (WAF/anti-bot hard block),
    the free-tier TinyFish fetch API (cloud-side rendering) is the first
    cloud fallback when TINYFISH_SCRAPE_FALLBACK is on; when that fails too
    and JINA_SCRAPE_FALLBACK is on, the Jina reader (r.jina.ai, cloud-side
    rendering) is consulted; and when even that fails and
    EXA_SCRAPE_FALLBACK is on, the Exa contents API (cloud-fetched page text)
    is consulted after it. Fast-path results carry "transport": "http";
    TinyFish results "transport": "tinyfish"; Jina results "transport":
    "jina"; Exa results "transport": "exa" (browser results are unchanged).
    """
    if session is None and HTTP_FASTPATH_ENABLED:
        try:
            content = await http_scrape(url, mode=mode)
            logger.info("HTTP fast path served %s (mode=%s)", url, mode)
            return {**content, "transport": "http"}
        except HttpFastpathEscalation as exc:
            logger.info("HTTP fast path escalated for %s: %s", url, exc.reason)
        except Exception as exc:
            logger.warning("HTTP fast path failed for %s (%s) — escalating to browser", url, exc)
    try:
        content = await browser_scrape(url, mode=mode, session=session)
        failure = _scrape_failure(content)
        if failure is None:
            return content
        status = content.get("status")
        if not content.get("waf_challenge") and status not in (401, 403, 408, 429) and not (
            isinstance(status, int) and status >= 500
        ):
            raise HTTPException(status_code=502, detail=failure)
        raise RuntimeError(failure)
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise
        # First cloud fallback: TinyFish's fetch API is FREE tier (1,000
        # URLs/day, free on every account) — it renders in TinyFish's cloud,
        # so it can serve pages whose WAF defeats both our IP and our browser.
        # Never for named sessions (cookieless third party — login cookies
        # must not influence, or leak into, cloud-side fetches).
        if session is None and TINYFISH_SCRAPE_FALLBACK:
            logger.warning("Browser scrape failed for %s (%s) — TinyFish fetch as first cloud fallback", url, exc)
            try:
                content = await tinyfish_scrape(url, mode=mode)
                logger.info("TinyFish fetch served %s (mode=%s)", url, mode)
                if _scrape_failure(content):
                    raise RuntimeError(_scrape_failure(content))
                return {**content, "transport": "tinyfish"}
            except Exception as tinyfish_exc:
                logger.warning("TinyFish fetch failed for %s: %s", url, tinyfish_exc)
        # Next cloud fallback: Jina's reader (paid — bills >=10k tokens per
        # search-side request; the reader is rate-limited) renders the page
        # in Jina's own cloud, so it can serve pages whose WAF defeats both
        # our IP and our browser.
        # Never for named sessions (cookieless third party — login cookies
        # must not influence, or leak into, cloud-side fetches).
        if session is None and JINA_SCRAPE_FALLBACK:
            logger.warning("Browser scrape failed for %s (%s) — Jina reader as last resort", url, exc)
            try:
                content = await jina_scrape(url, mode=mode)
                logger.info("Jina reader served %s (mode=%s)", url, mode)
                if _scrape_failure(content):
                    raise RuntimeError(_scrape_failure(content))
                return {**content, "transport": "jina"}
            except Exception as jina_exc:
                logger.warning("Jina reader failed for %s: %s", url, jina_exc)
        # Even further last resort: the Exa contents API — paid, key-gated,
        # and only reached after the browser AND the Jina reader both failed.
        # Same session rule as Jina: never for named sessions.
        if session is None and EXA_SCRAPE_FALLBACK:
            logger.warning("Scrape failed for %s (%s) — Exa contents as final resort", url, exc)
            try:
                content = await exa_scrape(url, mode=mode)
                logger.info("Exa contents served %s (mode=%s)", url, mode)
                if _scrape_failure(content):
                    raise RuntimeError(_scrape_failure(content))
                return {**content, "transport": "exa"}
            except Exception as exa_exc:
                logger.warning("Exa contents failed for %s: %s", url, exa_exc)
        raise


def _scrape_failure(content: dict[str, Any]) -> str | None:
    if content.get("waf_challenge"):
        return "Browser returned an unresolved WAF/CAPTCHA challenge"
    status = content.get("status")
    if isinstance(status, int) and status >= 400:
        return f"Target returned HTTP {status}"
    return None


@app.post("/scrape")
async def scrape(req: ScrapeRequest) -> dict[str, Any]:
    """Scrape a single URL: shaped-TLS HTTP fetch first, stealth browser
    (Camoufox) for anything that needs JS or trips a WAF challenge.

    Bypasses Cloudflare, DataDome, PerimeterX, Akamai, and other bot detection.
    Returns clean markdown (extract mode) or raw HTML + text (fetch mode).
    """
    await asyncio.to_thread(_validate_public_url, req.url)
    cached = await _cache_get(req.url, req.mode, req.session)
    if cached is not None:
        return {**cached, "cached": True}
    try:
        content = await _scrape_with_transports(req.url, mode=req.mode, session=req.session)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Scrape error: {exc}")
    if _cacheable(content):
        _cache_set(req.url, req.mode, content, req.session)
    return content


# ---------------------------------------------------------------------------
#  Search + Scrape (the Exa-style combined endpoint)
# ---------------------------------------------------------------------------

@app.post("/search_and_scrape")
async def search_and_scrape(req: SearchAndScrapeRequest) -> dict[str, Any]:
    """Search (with fallbacks), then scrape each result URL through the
    cheapest transport that serves it (HTTP fast path → stealth browser).

    This is the primary "Exa-like" endpoint: get search results with full page content.
    Results are scraped concurrently for speed.
    """
    try:
        results = await _search_with_fallbacks(
            req.query,
            categories=req.categories,
            language=req.language,
            pageno=1,
            time_range=None,
            safesearch=0,
            max_results=req.max_results,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Search error: {exc}")

    url_results = [r for r in results.get("results", []) if r.get("url")]
    if not url_results:
        return {"query": req.query, "results": [], "scraped": [], "fallback": results.get("fallback")}

    # If the Jina or Exa stage served the search, the page texts were already
    # fetched server-side — reuse those reads instead of paying a second
    # scrape (and the results only reached Jina/Exa after every self-hosted
    # search transport failed). Markdown-only, so extract mode reuses them;
    # fetch mode still goes through the local transports.
    jina_pages: dict[str, dict[str, str]] = results.pop("jina_pages", None) or {}
    exa_pages: dict[str, dict[str, str]] = results.pop("exa_pages", None) or {}

    async def scrape_one(result: dict) -> dict:
        url = result.get("url", "")
        # SSRF guard: never hand a private/internal URL to the browser, even if a
        # search engine returned it. DNS runs in a worker thread — with up to
        # 50 results gathered concurrently, on-loop resolution would serialize
        # and stall the whole event loop.
        try:
            if not await asyncio.to_thread(_is_public_url, url):
                return {**result, "content": None, "scrape_error": "blocked: internal or private address"}
        except Exception as exc:  # one bad result URL must not abort the batch
            return {**result, "content": None, "scrape_error": f"blocked: invalid URL ({exc})"}
        cached = await _cache_get(url, req.scrape_mode, req.session)
        if cached is not None:
            return {**result, "content": cached, "cached": True}
        page = jina_pages.get(url)
        transport = "jina"
        if page is None:
            page = exa_pages.get(url)
            transport = "exa"
        if page and req.scrape_mode == "extract" and req.session is None:
            content = {
                "url": url,
                "title": page.get("title") or result.get("title") or "",
                "markdown": page.get("markdown") or "",
                "tables": [],
                "status": 200,
                "transport": transport,
            }
            if _cacheable(content):
                _cache_set(url, req.scrape_mode, content, req.session)
            return {**result, "content": content}
        try:
            content = await _scrape_with_transports(url, mode=req.scrape_mode, session=req.session)
            if _cacheable(content):
                _cache_set(url, req.scrape_mode, content, req.session)
            return {**result, "content": content}
        except Exception as exc:
            return {**result, "content": None, "scrape_error": str(exc)}

    outcomes = await asyncio.gather(*[scrape_one(r) for r in url_results], return_exceptions=True)
    scraped = []
    for result, outcome in zip(url_results, outcomes):
        if isinstance(outcome, BaseException):
            logger.warning("Scrape task failed for %s: %s", result.get("url"), outcome)
            scraped.append({**result, "content": None, "scrape_error": f"scrape failed: {outcome}"})
        else:
            scraped.append(outcome)
    return {
        "query": req.query,
        "number_of_results": results.get("number_of_results", 0),
        "results": scraped,
        "fallback": results.get("fallback"),
        "provider": results.get("provider"),
        "fallback_used": results.get("fallback_used", False),
        "attempts": results.get("attempts", []),
        "filters_applied": results.get("filters_applied", {}),
    }


# ---------------------------------------------------------------------------
#  Crawl (stealth browser)
# ---------------------------------------------------------------------------

@app.get("/crawl")
async def crawl(
    url: str = Query(..., max_length=8192, description="Root URL to crawl"),
    depth: int = Query(2, ge=1, le=5),
    max_pages: int = Query(50, ge=1, le=200),
    session: str | None = Query(None, max_length=64, pattern=_SESSION_NAME_PATTERN, description="Named session for login persistence"),
) -> dict[str, Any]:
    """Crawl a whole site via the stealth browser (auto-handles SPA/JS + lazy-load)."""
    await asyncio.to_thread(_validate_public_url, url)
    try:
        return await browser_crawl(url, depth=depth, max_pages=max_pages, session=session)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Browser crawl error: {exc}")


# ---------------------------------------------------------------------------
#  Named sessions (login persistence)
# ---------------------------------------------------------------------------

@app.post("/sessions")
async def create_session(req: SessionRequest) -> dict[str, Any]:
    """Create (or return) a named long-lived browser context.

    Scrapes that pass the same `session` name reuse this context, so cookies
    and localStorage persist across calls (e.g. log in once, scrape many
    authenticated pages). Sessions live until DELETE /sessions/{name} or a
    bridge/browser restart. Bounded by CAMOUFOX_MAX_SESSIONS.
    """
    try:
        created = await browser_create_session(req.name)
    except SessionLimitError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Browser session error: {exc}")
    return {"name": req.name, "created": created}


@app.get("/sessions")
async def list_sessions() -> dict[str, Any]:
    """List the names of live browser sessions."""
    return {"sessions": browser_list_sessions()}


@app.post("/sessions/{name}/cookies")
async def import_session_cookies(
    req: SessionCookiesRequest,
    name: str = Path(..., pattern=_SESSION_NAME_PATTERN, description="Session name"),
) -> dict[str, Any]:
    """Import cookies into a named session (login persistence).

    Use a browser extension/devtools export to obtain the cookie list, then
    POST it here. Local storage cannot be imported through this endpoint.
    """
    cookies = [cookie.model_dump(exclude_none=True, by_alias=True) for cookie in req.cookies]
    try:
        updated = await browser_set_session_cookies(name, cookies)
    except Exception as exc:
        if not browser_connected():
            raise HTTPException(status_code=502, detail=f"Browser session error: {exc}") from exc
        raise HTTPException(status_code=400, detail=f"Invalid cookie data: {exc}") from exc
    if not updated:
        raise HTTPException(status_code=404, detail=f"Session not found: {name}")
    return {"name": name, "cookies": len(cookies)}


@app.delete("/sessions/{name}")
async def delete_session(name: str = Path(..., pattern=_SESSION_NAME_PATTERN, description="Session name")) -> dict[str, Any]:
    """Close and forget a named browser session."""
    try:
        deleted = await browser_close_session(name)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Browser session error: {exc}") from exc
    _cache_invalidate_session(name)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Session not found: {name}")
    return {"name": name, "deleted": True}


# ---------------------------------------------------------------------------
#  Web search via the stealth browser (not SearXNG)
# ---------------------------------------------------------------------------

@app.get("/web_search")
async def web_search(
    q: str = Query(..., min_length=1, max_length=1000, description="Search query"),
    count: int = Query(10, ge=1, le=30),
) -> dict[str, Any]:
    """Web search through the stealth browser (real browser, no SERP API).

    Tries BROWSER_SEARCH_ENGINES in order (google → duckduckgo → duckduckgo
    lite by default), returning the first engine that yields results."""
    try:
        return await browser_web_search(q, count=count, engines=BROWSER_SEARCH_ENGINES)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Browser search error: {exc}")


# ---------------------------------------------------------------------------
#  Jina AI (optional) — explicit access to the last-resort cloud transports
# ---------------------------------------------------------------------------

def _jina_http_exception(exc: JinaError) -> HTTPException:
    """Map a JinaError onto the bridge's HTTP surface (429 carries Retry-After)."""
    headers = {"Retry-After": str(int(exc.retry_after))} if exc.retry_after else None
    return HTTPException(status_code=exc.bridge_status, detail=str(exc), headers=headers)


@app.get("/jina_search")
async def jina_search_endpoint(
    q: str = Query(..., min_length=1, max_length=1000, description="Search query"),
    max_results: int = Query(5, ge=1, le=20, description="Max results (s.jina.ai serves at most 20 per request)"),
) -> dict[str, Any]:
    """Search via the Jina AI Search API (s.jina.ai) — optional transport.

    Requires JINA_ENABLED=true and, for s.jina.ai, a JINA_API_KEY. Each
    request bills a fixed >=10k tokens server-side; the same transport is
    applied automatically as the final search fallback when enabled.
    """
    try:
        return await jina_search(q, max_results=max_results)
    except JinaError as exc:
        raise _jina_http_exception(exc)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Jina search error: {exc}")


@app.post("/jina_scrape")
async def jina_scrape_endpoint(req: ScrapeRequest) -> dict[str, Any]:
    """Scrape a URL via the Jina AI Reader API (r.jina.ai) — optional transport.

    Requires JINA_ENABLED=true. Rendering happens in Jina's cloud, so pages
    whose WAF defeats the local stack can still come through (anonymous use
    is rate-limited to 20 RPM; a JINA_API_KEY raises that to 500 RPM). Named
    sessions are rejected — the reader is a cookieless third-party fetch.
    """
    await asyncio.to_thread(_validate_public_url, req.url)
    if req.session:
        raise HTTPException(
            status_code=400,
            detail="Named sessions apply to the stealth browser only — the Jina reader is a cookieless cloud fetch",
        )
    if jina_status() == "off":
        raise HTTPException(status_code=503, detail="Jina integration is disabled (JINA_ENABLED=false)")
    cached = await _cache_get(req.url, req.mode, transport="jina")
    if cached is not None:
        return {**cached, "transport": "jina", "cached": True}
    try:
        content = await jina_scrape(req.url, mode=req.mode)
    except JinaError as exc:
        raise _jina_http_exception(exc)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Jina scrape error: {exc}")
    if _cacheable(content):
        _cache_set(req.url, req.mode, content, transport="jina")
    return {**content, "transport": "jina"}


# ---------------------------------------------------------------------------
#  Exa (optional) — explicit access to the last-resort cloud transports
# ---------------------------------------------------------------------------

def _exa_http_exception(exc: ExaError) -> HTTPException:
    """Map an ExaError onto the bridge's HTTP surface (429 carries Retry-After)."""
    headers = {"Retry-After": str(int(exc.retry_after))} if exc.retry_after else None
    return HTTPException(status_code=exc.bridge_status, detail=str(exc), headers=headers)


@app.get("/exa_search")
async def exa_search_endpoint(
    q: str = Query(..., min_length=1, max_length=1000, description="Search query"),
    max_results: int = Query(5, ge=1, le=20, description="Max results (1-20)"),
) -> dict[str, Any]:
    """Search via the Exa API (api.exa.ai /search) — optional transport.

    Requires EXA_ENABLED=true and an EXA_API_KEY (the REST API has no
    anonymous tier). Returns clean results with page text; the same transport
    is applied automatically as the final search fallback (after Jina) when
    enabled.
    """
    try:
        return await exa_search(q, max_results=max_results)
    except ExaError as exc:
        raise _exa_http_exception(exc)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Exa search error: {exc}")


@app.post("/exa_scrape")
async def exa_scrape_endpoint(req: ScrapeRequest) -> dict[str, Any]:
    """Scrape a URL via the Exa Contents API (api.exa.ai /contents) — optional transport.

    Requires EXA_ENABLED=true and an EXA_API_KEY. The page text is fetched in
    Exa's cloud, so pages whose WAF defeats the local stack can still come
    through; Exa returns cleaned text, never raw HTML (fetch mode degrades to
    the cleaned text). Named sessions are rejected — a cookieless third-party
    fetch must not see login cookies.
    """
    await asyncio.to_thread(_validate_public_url, req.url)
    if req.session:
        raise HTTPException(
            status_code=400,
            detail="Named sessions apply to the stealth browser only — the Exa contents API is a cookieless cloud fetch",
        )
    if exa_status() == "off":
        raise HTTPException(status_code=503, detail="Exa integration is disabled (EXA_ENABLED=false)")
    if exa_status() == "unconfigured":
        raise HTTPException(status_code=503, detail="Exa requires EXA_API_KEY")
    cached = await _cache_get(req.url, req.mode, transport="exa")
    if cached is not None:
        return {**cached, "transport": "exa", "cached": True}
    try:
        content = await exa_scrape(req.url, mode=req.mode)
    except ExaError as exc:
        raise _exa_http_exception(exc)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Exa scrape error: {exc}")
    if _cacheable(content):
        _cache_set(req.url, req.mode, content, transport="exa")
    return {**content, "transport": "exa"}


# ---------------------------------------------------------------------------
#  Ceramic (optional) — explicit access to the last-resort search transport
# ---------------------------------------------------------------------------

def _ceramic_http_exception(exc: CeramicError) -> HTTPException:
    """Map a CeramicError onto the bridge's HTTP surface (429 carries Retry-After)."""
    headers = {"Retry-After": str(int(exc.retry_after))} if exc.retry_after else None
    return HTTPException(status_code=exc.bridge_status, detail=str(exc), headers=headers)


@app.get("/ceramic_search")
async def ceramic_search_endpoint(
    q: str = Query(..., min_length=1, max_length=1000, description="Search query"),
    max_results: int = Query(5, ge=1, le=20, description="Max results (1-20)"),
) -> dict[str, Any]:
    """Search via the Ceramic API (api.ceramic.ai /search) — optional transport.

    Requires CERAMIC_ENABLED=true and a CERAMIC_API_KEY (no anonymous tier).
    Ceramic is search-only (no contents endpoint, so it never joins the scrape
    chain); the same transport is applied automatically as the final search
    fallback (after Exa) when enabled.
    """
    try:
        return await ceramic_search(q, max_results=max_results)
    except CeramicError as exc:
        raise _ceramic_http_exception(exc)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Ceramic search error: {exc}")


# ---------------------------------------------------------------------------
#  TinyFish (optional) — explicit access to the FREE-tier cloud transports
# ---------------------------------------------------------------------------

def _tinyfish_http_exception(exc: TinyFishError) -> HTTPException:
    """Map a TinyFishError onto the bridge's HTTP surface (429 carries Retry-After)."""
    headers = {"Retry-After": str(int(exc.retry_after))} if exc.retry_after else None
    return HTTPException(status_code=exc.bridge_status, detail=str(exc), headers=headers)


@app.get("/tinyfish_search")
async def tinyfish_search_endpoint(
    q: str = Query(..., min_length=1, max_length=1000, description="Search query"),
    max_results: int = Query(5, ge=1, le=20, description="Max results (1-20; the API returns a fixed page, sliced client-side)"),
) -> dict[str, Any]:
    """Search via the TinyFish Search API (api.search.tinyfish.ai) — optional transport.

    Requires TINYFISH_ENABLED=true and a TINYFISH_API_KEY (X-API-Key scheme;
    no anonymous tier). Free tier: 12,000 queries/day, 30/min — never retried
    automatically, 429s surface the upstream Retry-After. The same transport
    is applied automatically as the first cloud search fallback (before the
    paid Jina/Exa/Ceramic stages) when enabled.
    """
    try:
        return await tinyfish_search(q, max_results=max_results)
    except TinyFishError as exc:
        raise _tinyfish_http_exception(exc)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"TinyFish search error: {exc}")


@app.post("/tinyfish_scrape")
async def tinyfish_scrape_endpoint(req: ScrapeRequest) -> dict[str, Any]:
    """Fetch a URL via the TinyFish Fetch API (api.fetch.tinyfish.ai) — optional transport.

    Requires TINYFISH_ENABLED=true and a TINYFISH_API_KEY. The page is
    fetched in TinyFish's cloud, so pages whose WAF defeats the local stack
    can still come through. Free tier: 1,000 URLs/day, 150/min. Named
    sessions are rejected — a cookieless third-party fetch must not see
    login cookies.
    """
    await asyncio.to_thread(_validate_public_url, req.url)
    if req.session:
        raise HTTPException(
            status_code=400,
            detail="Named sessions apply to the stealth browser only — the TinyFish fetch API is a cookieless cloud fetch",
        )
    if tinyfish_status() == "off":
        raise HTTPException(status_code=503, detail="TinyFish integration is disabled (TINYFISH_ENABLED=false)")
    if tinyfish_status() == "unconfigured":
        raise HTTPException(status_code=503, detail="TinyFish requires TINYFISH_API_KEY")
    cached = await _cache_get(req.url, req.mode, transport="tinyfish")
    if cached is not None:
        return {**cached, "transport": "tinyfish", "cached": True}
    try:
        content = await tinyfish_scrape(req.url, mode=req.mode)
    except TinyFishError as exc:
        raise _tinyfish_http_exception(exc)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"TinyFish scrape error: {exc}")
    if _cacheable(content):
        _cache_set(req.url, req.mode, content, transport="tinyfish")
    return {**content, "transport": "tinyfish"}


# ---------------------------------------------------------------------------
#  Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    host = os.environ.get("BRIDGE_HOST", "0.0.0.0")
    port = int(os.environ.get("BRIDGE_PORT", "8000"))
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        level = "INFO"
    # The request middleware already logs every non-health request through the
    # redacting logger; disable Uvicorn's duplicate access line.
    uvicorn.run(app, host=host, port=port, log_level=level.lower(), access_log=False)
