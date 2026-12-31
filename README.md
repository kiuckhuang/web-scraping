# Web Scrape Stack: [SearXNG](https://github.com/searxng/searxng) + [Camoufox](https://github.com/daijro/camoufox)

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](https://github.com/the-shop/mitnc/blob/main/LICENSE)

A self-hosted, Podman-based search-and-scrape stack that combines:

- **[SearXNG](https://github.com/searxng/searxng)** — optional privacy metasearch engine, disabled by default (`SEARXNG_ENABLED=false`) because upstream engines can block automated requests
- **[Camoufox](https://github.com/daijro/camoufox)** — anti-detect [Firefox](https://www.mozilla.org/firefox/) fork whose fingerprint patches live at the C++ level (not JS injection), serving stealth scraping over Playwright's websocket protocol
- **Bridge** — a [FastAPI](https://fastapi.tiangolo.com/) + [Model Context Protocol](https://modelcontextprotocol.io/) service that orchestrates both into a unified API (like [Exa](https://exa.ai/), but self-hosted and free)


## Quick Start

### Prerequisites

- [Podman](https://podman.io/) 4.x+ with `podman compose` (or [podman-compose](https://github.com/containers/podman-compose)) — on Apple-silicon Macs the runtime is auto-selected instead: [Apple `container`](https://github.com/apple/container) when installed (macOS 26+), else podman; see [Running with Apple container](#running-with-apple-container-macos)
- ~4 GB free RAM for the default ceilings (Camoufox 4 GB, Bridge 1 GB, MCP 512 MB; SearXNG adds up to 1 GB when enabled) — lower `CAMOUFOX_MEM_LIMIT` on smaller hosts

```bash
make init && make up && make test
```

This generates secrets, starts enabled services, and runs unit and integration tests.
`make test` checks browser readiness, performs a live search, and verifies that
MCP advertises `search_web`, `scrape_url`, and `search_and_scrape`. It uses
the configured MCP key and closes its test session after discovery. For
network-free unit tests, run `make test-unit` instead.

Search uses the browser by default, SearXNG when enabled, followed by enabled TinyFish/Jina/Exa/Ceramic fallbacks. Then point your AI agent at the MCP server (see [MCP Server](#mcp-server-for-ai-agents) below).

### Running with Apple container (macOS)

On Apple-silicon Macs the runtime is **auto-selected**: podman on Linux (and
CI), Apple's native [`container` runtime](https://github.com/apple/container)
on macOS when its CLI is installed — no podman machine, containers run
directly on the Virtualization framework. Force a runtime explicitly with
`make CONTAINER=podman ...` or `make CONTAINER=container ...`. Every Makefile
target works with either:

```bash
make init
make CONTAINER=container up        # build/pull images, start + health-check everything
make CONTAINER=container test      # unit + integration tests
make CONTAINER=container logs      # follow logs from all services
make CONTAINER=container down
make CONTAINER=container rebuild   # rebuild images, then restart
```

Apple `container` ships no compose implementation, no healthchecks and no
restart policies. `scripts/apple_compose.py` fills those gaps by translating
`podman-compose.yml` into native `container` CLI calls: it builds or pulls the
images, creates the named volumes, starts services in `depends_on` order and
replicates each compose healthcheck with `container exec` probes.

One-time setup the adapter handles for you:

- `container system start` — the runtime's system service (installs the
  default Linux kernel on first use)
- The adapter uses the `[dns]` domain in `~/.config/container/config.toml`.
  If missing, it backs up the existing file and sets `domain = "test"`.
  Set `APPLE_CONTAINER_DNS_DOMAIN` to choose another default or
  `APPLE_CONTAINER_SKIP_DNS_SETUP=1` to require a manually configured domain.
  Adding the domain restarts the container system if containers are running,
  interrupting other workloads on the host.

With a registered domain (`sudo container system dns create test` for the
default), the adapter rewrites internal URLs like `http://bridge:8000` to
`http://bridge.test:8000`. Otherwise it uses live container IPs and recreates
the stack on each `make up` because those IPs can change.

Known divergences from the podman runtime (same images, env and host ports):

- All services share Apple container's `default` network — the
  `internal`/`edge` segmentation shown in the architecture diagram is not
  enforced between containers.
- `restart: unless-stopped` is ignored: containers do not auto-restart after a
  crash or reboot; `pids_limit` and `security_opt: no-new-privileges` have no
  equivalent and are skipped.
- Health is enforced by the adapter at start time rather than by the runtime.
- The build tool is `container build` (BuildKit-based); image tags, build args
  and layer caching behave the same.

#### Troubleshooting: published ports reset connections (Local Network privacy)

If containers are healthy but `curl http://127.0.0.1:8000/health` resets —
with `No route to host (errno 65)` in `container system logs` — macOS is
denying the runtime helper access to the local network
([apple/container#1702](https://github.com/apple/container/issues/1702)).
`make up` detects this and prints the fix:

1. System Settings → Privacy & Security → **Local Network**
2. Enable **container-runtime-linux** (and **container** if listed)
3. `container system stop && container system start`

No rebuild or re-run needed — containers keep running. This mainly affects
source builds (ad-hoc signed helpers); the signed release installer usually
gets the permission prompt automatically on first run.

#### Troubleshooting: podman containers crash with SIGILL on Apple M4/M5

On M4/M5 Macs, podman's AppleHV machine advertises SVE/SME2 CPU features to
guests that Apple's Hypervisor.framework does not actually execute
([podman#28312](https://github.com/podman-container-tools/podman/issues/28312)).
Software that trusts the advertised flags (pydantic-core, .NET, glibc SIMD
paths) dies with `exit 132` / `Illegal instruction` — e.g. the MCP service
crash-loops while Bridge (different pydantic code paths) runs fine. Apple's
Virtualization.framework masks these features, which is why the Apple
container runtime is unaffected. Options, in order:

- use the Apple container runtime (auto-selected on macOS by this repo)
- upgrade to podman 6.x, whose default `libkrun` provider filters the
  features out ([libkrun#338](https://github.com/containers/libkrun/pull/338)),
  then recreate the machine: `podman machine rm -f … && podman machine init`

### Architecture

```mermaid
flowchart TB
    subgraph external["External (other machines)"]
        client["Your app or AI agent"]
    end
    subgraph edge["edge network (exposed)"]
        mcp["MCP HTTP\n127.0.0.1:9100/mcp"]
        bridge["Bridge\nFastAPI orchestration\n127.0.0.1:8000"]
    end
    subgraph internal["internal network (localhost only)"]
        searx["SearXNG\nJSON search API\n127.0.0.1:8888"]
        camoufox["Camoufox\nanti-detect Firefox over Playwright WS\ninternal network only"]
        valkey["Valkey\ncache and limiter"]
        guard["Egress guard\nDNS-pinned connections"]
    end

    client --> mcp
    mcp --> bridge
    bridge -->|search| searx
    bridge -->|scrape, crawl, browser search| camoufox
    searx --> valkey
    camoufox --> guard
    bridge -->|HTTP fast path| guard
```

> **Security model:** Core services and MCP bind to `127.0.0.1` on the host by default. Set `MCP_BIND_HOST` to a non-loopback address only when remote access is intentional; a non-empty `MCP_API_KEY` is required in that mode. MCP is on the `edge` network only; it can talk to Bridge but cannot reach SearXNG, Camoufox, or Valkey directly.
>
> Loopback publishing still means *any website you visit* can reach these ports
> from your browser. Defenses in depth: the Bridge rejects cross-site requests
> (foreign `Origin` headers and `<img>`/`<script>` embeds — see
> `reject_foreign_origin`); MCP validates `Host`/`Origin` (DNS-rebinding
> protection) and requires its bearer token for anything proxied or
> browser-originated; the Camoufox Playwright websocket — which has no auth and
> is exempt from CORS — is **not published to the host at all** by default.
> SearXNG's UI/API remains reachable from your browser by design (it is a web
> UI); keep `PORT_SEARXNG` bound to loopback and do not port-forward it.

### Request Flow

```mermaid
sequenceDiagram
    participant A as App or AI agent
    participant M as MCP server
    participant B as Bridge
    participant S as SearXNG
    participant F as Camoufox

    A->>M: search_web or search_and_scrape
    M->>B: HTTP request
    B->>S: /search?format=json
    S-->>B: ranked URLs and snippets
    opt search_and_scrape
        par each result URL
            B->>F: page navigation over Playwright WS
            F-->>B: HTML or extracted content
        end
    end
    B-->>M: JSON response
    M-->>A: MCP tool result
```

### Services

| Service    | Port (bind)  | Purpose                                      |
|------------|--------------|----------------------------------------------|
| [SearXNG](https://github.com/searxng/searxng) | 8888 (127.0.0.1) | Metasearch web UI + JSON API             |
| [Valkey](https://github.com/valkey-io/valkey) | —     | Redis-compatible cache for SearXNG           |
| [Camoufox](https://github.com/daijro/camoufox) | — (internal only) | Anti-detect Firefox (Playwright WS endpoint; not host-published by default) |
| Bridge     | 8000 (127.0.0.1) | Unified REST API ([FastAPI](https://fastapi.tiangolo.com/)) |
| MCP        | 9100 (127.0.0.1 by default) | Streamable HTTP server for AI agents ([MCP](https://modelcontextprotocol.io/)) |
| Egress guard | 8081/8082 (internal only) | DNS-pinned browser/HTTP connections; optional upstream proxy chaining |

Interactive API docs at `http://localhost:8000/docs`.

### Manual Testing (troubleshooting)

```bash
# Check all services
curl http://localhost:8000/health

# Search the web (configured provider chain)
curl 'http://localhost:8000/search?q=podman+tutorial&max_results=3'

# Scrape a bot-protected page (stealth browser)
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "mode": "extract"}'

# Search + scrape in one call (Exa-style)
curl -X POST http://localhost:8000/search_and_scrape \
  -H 'Content-Type: application/json' \
  -d '{"query": "rust async programming", "max_results": 3}'
```

`make test-search` probes the Bridge and, when enabled, SearXNG separately and reports usable
result counts, latency, provider, and engine failure reasons. For an opt-in
multi-query benchmark:

```bash
python3 scripts/search_diagnostic.py --query "python asyncio documentation" --query "Hong Kong weather"
```

## REST API

### `GET /search`

Search the web through the configured browser/SearXNG provider chain.

| Parameter     | Type   | Default | Description                          |
|---------------|--------|---------|--------------------------------------|
| `q`           | string | —       | Search query (required)              |
| `categories`  | string | —       | Comma-separated: `general,it,images` |
| `language`    | string | `en`    | Language code                        |
| `pageno`      | int    | `1`     | Page number                          |
| `time_range`  | string | —       | `day`, `week`, `month`, or `year`    |
| `safesearch`  | int    | `0`     | 0=off, 1=moderate, 2=strict          |
| `max_results` | int    | `10`    | Truncate to N results                |

### `POST /scrape`

Scrape a single URL. Static pages are served by an HTTP fast path — [curl_cffi](https://curl-cffi.readthedocs.io/) with a Chrome-shaped TLS (JA3/JA4) fingerprint, no browser — and anything that needs JavaScript or trips a WAF challenge escalates to the [Camoufox](https://github.com/daijro/camoufox) stealth browser, which bypasses [Cloudflare](https://www.cloudflare.com/), [DataDome](https://datadome.co/), [PerimeterX](https://www.perimeterx.com/), and [Akamai](https://www.akamai.com/). Fast-path results carry `"transport": "http"`; named sessions always use the browser (login persistence needs its cookie contexts).

```json
{"url": "https://protected-site.com", "mode": "extract"}
```

- `mode: "extract"` — clean markdown + tables (default)
- `mode: "fetch"` — raw HTML + text

### `POST /search_and_scrape`

Search through the configured provider chain, then scrape each result URL concurrently through the cheapest transport that serves it (HTTP fast path → stealth browser). This is the primary Exa-style endpoint.

```json
{"query": "best practices for kubernetes security", "max_results": 5, "scrape_mode": "extract"}
```

### `GET /crawl`

Crawl a whole website via the stealth browser (auto-handles SPA/JS + lazy-load).

| Parameter  | Type | Default | Description           |
|------------|------|---------|-----------------------|
| `url`      | str  | —       | Root URL (required)   |
| `depth`    | int  | `2`     | Crawl depth (1–5)     |
| `max_pages`| int  | `50`    | Max pages (1–200)     |

### `GET /web_search`

Web search through the stealth browser (real browser search, not SearXNG). Useful when SearXNG engines are rate-limited.

### `GET /jina_search` and `POST /jina_scrape` (optional)

Explicit access to the optional [Jina AI](https://github.com/jina-ai/reader) transports (disabled unless `JINA_ENABLED=true` in `.env`). `POST /jina_scrape` validates the URL against the same SSRF guard as `/scrape`; named sessions are rejected (the reader is a cookieless cloud fetch).

```bash
curl 'http://localhost:8000/jina_search?q=podman+tutorial&max_results=5'
curl -X POST http://localhost:8000/jina_scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "mode": "extract"}'
```

### `GET /exa_search` and `POST /exa_scrape` (optional)

Explicit access to the optional [Exa](https://exa.ai/) transports (disabled unless `EXA_ENABLED=true` in `.env`). The REST API requires an `EXA_API_KEY` — there is no anonymous tier. `POST /exa_scrape` validates the URL against the same SSRF guard as `/scrape`; named sessions are rejected (the contents API is a cookieless cloud fetch, and Exa never returns raw HTML — fetch mode degrades to cleaned text).

```bash
curl 'http://localhost:8000/exa_search?q=neural+web+search&max_results=5'
curl -X POST http://localhost:8000/exa_scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "mode": "extract"}'
```

### `GET /ceramic_search` (optional)

Explicit access to the optional [Ceramic](https://ceramic.ai/) search transport (disabled unless `CERAMIC_ENABLED=true` in `.env`). The REST API requires a `CERAMIC_API_KEY` — there is no anonymous tier. Ceramic is **search-only** (keyword query, 1–50 words; results carry title/url/page-content snippet) — the API has no contents endpoint, so it never joins the scrape chain.

```bash
curl 'http://localhost:8000/ceramic_search?q=california+rental+laws&max_results=5'
```

### `GET /tinyfish_search` + `POST /tinyfish_scrape` (optional, free tier)

Explicit access to the optional [TinyFish](https://www.tinyfish.ai/) transports (disabled unless `TINYFISH_ENABLED=true` in `.env`). The REST APIs require a `TINYFISH_API_KEY` (sent as `X-API-Key` — no anonymous tier). **Free tier only**: search (12,000 queries/day, 30/min) and fetch (1,000 URLs/day, 150/min) are free on every account; the wallet-metered TinyFish surfaces (automation, datasets, deep research) are deliberately not implemented. `POST /tinyfish_scrape` validates the URL against the same SSRF guard as `/scrape`; named sessions are rejected (the fetch API is a cookieless cloud fetch). The Search API has no result-count parameter — results are sliced client-side to `max_results`.

```bash
curl 'http://localhost:8000/tinyfish_search?q=california+rental+laws&max_results=5'
curl -X POST http://localhost:8000/tinyfish_scrape -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/", "mode": "extract"}'
```

### `GET /health`

Check the browser, SearXNG (when enabled), and the optional TinyFish/Jina/Exa/Ceramic configuration state.

## MCP Server (for AI Agents)

The stack includes a dedicated MCP container (`ws-mcp`) that exposes the search and scrape tools over the [MCP](https://modelcontextprotocol.io/) Streamable HTTP transport on port 9100. It calls the bridge REST API internally — no local Python or modules required. [OpenCode](https://opencode.ai/), [Claude Desktop](https://claude.ai/download), [Cursor](https://www.cursor.com/), and any MCP-compatible client can connect to it as a remote MCP server.

### Add to opencode

Copy `opencode.jsonc.example` to `opencode.jsonc` (or merge into your existing config):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "web-scrape": {
      "type": "remote",
      "url": "http://localhost:9100/mcp",
      "enabled": true
    }
  }
}
```

For a **remote** connection (different machine), add the `Authorization` header:

```jsonc
{
  "mcp": {
    "web-scrape": {
      "type": "remote",
      "url": "http://YOUR_HOST:9100/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_MCP_API_KEY"
      }
    }
  }
}
```

### Add to Claude Desktop

```json
{
  "mcpServers": {
    "web-scrape": {
      "url": "http://localhost:9100/mcp"
    }
  }
}
```

For a **remote** connection, include the token:

```json
{
  "mcpServers": {
    "web-scrape": {
      "url": "http://YOUR_HOST:9100/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_MCP_API_KEY"
      }
    }
  }
}
```

> **Auth model:** Localhost (and podman/Apple-container-forwarded host connections, SNATed to the network gateway) bypass auth automatically, as does the bridge container; only those addresses are trusted (see `MCP_TRUSTED_CIDRS`), except browser-originated requests (`Origin` present) and reverse-proxied requests (`X-Forwarded-For`/`Forwarded`), which always require `Authorization: Bearer <MCP_API_KEY>`. When the published bind is loopback the transport also validates `Host`/`Origin` (DNS-rebinding protection; extend with `MCP_ALLOWED_HOSTS`). Set the key in `.env` (`MCP_API_KEY`) — `make init` generates one automatically and preserves it across re-runs. For a loopback TLS proxy, also set `MCP_TRUST_LOCAL=false`.

### MCP Tools

| Tool                 | Description                                              |
|----------------------|----------------------------------------------------------|
| `search_web`         | Search via the configured browser/SearXNG chain, with provider metadata |
| `scrape_url`         | Scrape a URL via the [Camoufox](https://github.com/daijro/camoufox) stealth browser |
| `search_and_scrape`  | Search + scrape top results (Exa-style combined)         |
| `crawl_site`         | Crawl a whole site via the stealth browser |
| `browser_search`     | Web search via the stealth browser (not SearXNG) |
| `jina_search`        | Search via the Jina AI Search API (only listed when `JINA_ENABLED=true`) |
| `jina_scrape`        | Scrape via the Jina AI Reader API (only listed when `JINA_ENABLED=true`) |
| `exa_search`         | Search via the Exa API with clean page content (only listed when `EXA_ENABLED=true`) |
| `exa_scrape`         | Fetch a URL's cleaned page text via the Exa Contents API (only listed when `EXA_ENABLED=true`) |
| `ceramic_search`     | Search via the Ceramic API with page-content snippets (only listed when `CERAMIC_ENABLED=true`) |
| `tinyfish_search`    | Search via the TinyFish Search API (only listed when `TINYFISH_ENABLED=true`) |
| `tinyfish_scrape`    | Fetch a URL's extracted content via the TinyFish Fetch API (only listed when `TINYFISH_ENABLED=true`) |
| `create_session`     | Create a named long-lived session (login persistence) |
| `delete_session`     | Close and forget a named session (drops its cookies) |
| `list_sessions`      | List live session names |

## Using Camoufox Directly (Playwright WS)

The `ws-camoufox` Playwright websocket endpoint is **not published to the host
by default**: the raw protocol has no token auth and WebSockets are exempt from
CORS, so a host publish would let any website you visit drive your browser
(from your own browser) — including reading named-session login contexts. The
Bridge reaches it over the internal network, which is all normal operation
needs.

For debugging you can publish it yourself: uncomment the `ports:` entry of the
`camoufox` service in `podman-compose.yml` (and set `PORT_CAMOUFOX` if you need
a specific host port), then recreate the container. Your [Playwright](https://playwright.dev/)
client must be the same minor version as the server (1.62.x), since Playwright's
remote protocol rejects mismatched clients:

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.firefox.connect("ws://localhost:9223/browser")
    page = browser.new_page()
    page.goto("https://bot.sannysoft.com")
    page.screenshot(path="stealth-check.png")
```

```javascript
import { firefox } from "playwright";
const browser = await firefox.connect("ws://localhost:9223/browser");
const page = await browser.newPage();
await page.goto("https://bot.sannysoft.com");
await page.screenshot({ path: "stealth-check.png" });
```

### Named Sessions (login persistence)

By default every scrape runs in a throwaway isolated context — no cookies
carry over. When a target needs a login, create a **named session** once and
pass its name on subsequent calls; cookies and localStorage persist across
calls within that session:

```bash
# 1. Create the session
curl -s -X POST localhost:8000/sessions -H 'Content-Type: application/json' -d '{"name": "github"}'

# 2. Import cookies from a browser/devtools export into that exact session.
#    (An external Playwright client cannot address the bridge's named context
#    by name; /scrape is GET-only, so POST login forms cannot be submitted.)
curl -s -X POST localhost:8000/sessions/github/cookies \
  -H 'Content-Type: application/json' \
  -d '{"cookies": [{"name": "sid", "value": "…", "url": "https://github.com"}]}'

# 3. Scrape authenticated pages with the same session
curl -s -X POST localhost:8000/scrape -H 'Content-Type: application/json' \
  -d '{"url": "https://github.com/settings/profile", "session": "github"}'

# 4. List / drop it when done
curl -s localhost:8000/sessions
curl -s -X DELETE localhost:8000/sessions/github
```

Cookie import is available through the REST endpoint above; it accepts the
Playwright cookie shape (`url`, or `domain` + `path`, plus optional
`httpOnly`/`secure`/`sameSite`). localStorage is not imported by this endpoint.

The MCP tools work the same way: `create_session` → pass `session: "github"`
to `scrape_url` / `search_and_scrape` / `crawl_site` → `list_sessions` /
`delete_session`. Caches are session-scoped (the same URL is fetched once per
session, not across sessions), sessions are bounded by
`CAMOUFOX_MAX_SESSIONS` (default 16), and all sessions die with the browser
connection — restart `ws-camoufox` and you start logged-out again. Sessions are
global to the bridge (single-tenant): anyone who can reach the REST/MCP API can
list, use, or delete them.

## Configuration

`.env` is your local configuration, not a copy of every runtime default.
Fresh `make init` creates just 15 everyday settings: credentials, provider
switches, search priority, proxy, host binding/IDs, and the managed SearXNG tag.
Timeouts, caches, ports and browser tuning already have working defaults in
Compose/code. Copy individual overrides from `.env.advanced.example` when
needed; the environment-variable table below remains the full reference.

### Keeping .env small and current

```bash
make init-preview                  # Preview updates; never prints API keys
make init                          # Preserve local choices; refresh managed image pins
python3 scripts/init.py --compact --dry-run  # Preview removal of redundant defaults
make init-compact                  # Back up .env and simplify it
```

| Setting | Existing `.env` behavior |
|---------|-------------------------|
| API keys and generated secrets | Preserved exactly, including explicit empty values; generated when missing or still a `change-me*` template placeholder |
| Enable/disable flags | Preserved, even when equal to the shipped default |
| Custom overrides / unknown settings | Preserved |
| Managed image pin (`SEARXNG_CHANNEL`) | Updated from `.env.example` by `make init` |
| Missing everyday settings | Added with the compact template's defaults |
| Advanced tuning defaults | Not added automatically |

Regular `make init` preserves your comments and file layout. Explicit
`make init-compact` regenerates the compact layout, retaining keys/flags and
custom overrides while removing only known advanced values that exactly
match the shipped defaults. It first saves an ignored, permission-600
`.env.backup-*` file, so previous values and comments are recoverable. Values
that differ from current defaults are retained. All writes are atomic and
permission-600; `make up`/`rebuild`/`update` still leave existing `.env` untouched.

The SearXNG image pin remains synchronized across both example files,
Compose and this README. Valkey's tag and Camoufox/Playwright build pins live
in Compose/Dockerfiles; `make init` updates only declared managed `.env` pins,
and `make build`/`update` picks up the other tracked build changes.

### Environment Variables

| Variable                | Default                  | Description                          |
|-------------------------|--------------------------|--------------------------------------|
| `SEARXNG_SECRET_KEY`    | (auto-generated)         | SearXNG instance secret; rendered into `server.secret_key` and exported as upstream's `SEARXNG_SECRET` |
| `SEARXNG_ENABLED` | `false` | Enable SearXNG searches/health probes; `make up` starts SearXNG and Valkey only when true |
| `SEARXNG_CHANNEL`       | `2026.12.26-34c191342`   | SearXNG image tag (change deliberately when updating) |
| `SEARXNG_URL`           | `http://searxng:8080`    | SearXNG URL (container-internal)     |
| `SEARXNG_CLIENT_TIMEOUT` | `18` | Bridge-to-SearXNG HTTP timeout (s), with headroom above engine timeout |
| `SEARXNG_BREAKER_THRESHOLD` | `2` | Failed/blocked general searches before skipping SearXNG (`0` disables) |
| `SEARXNG_BREAKER_COOLDOWN` | `60` | SearXNG transport breaker cooldown (s); specialized categories/bangs remain available |
| `SEARXNG_REQUEST_TIMEOUT` | `10`                   | Outgoing request timeout (s) per engine |
| `SEARXNG_MAX_REQUEST_TIMEOUT` | `15`              | Max allowed request timeout (s)     |
| `SEARXNG_BAN_TIME_ON_FAIL` | `5`                   | Engine ban duration (s) after a failed request |
| `SEARXNG_MAX_BAN_TIME_ON_FAIL` | `120`            | Upper cap on the engine ban (s)     |
| `SEARXNG_SUSPEND_TOO_MANY` | `180`                | How long an engine is suspended (s) after a 429 / rate-limit |
| `EGRESS_PROXY` | (unset)                   | Stack-wide egress proxy — SearXNG engines + Camoufox browser + HTTP fast path all route through it; the per-component knobs below override it per transport |
| `EGRESS_GUARD_HOST` | `egress-guard`            | Hostname used in the single-level egress-guard proxy URLs (Camoufox proxy, HTTP fast path). The provider proxies (Jina/Exa/Ceramic/TinyFish) inline the bare `egress-guard` hostname in their defaults instead (compose cannot nest variable interpolation); on the Apple runtime `scripts/apple_compose.py` DNS-qualifies bare service hostnames via `qualify_url()` |
| `SEARXNG_OUTGOING_PROXY` | (unset)               | Outbound proxy for engine requests; overrides `EGRESS_PROXY` for SearXNG (unset = inherit it, else direct) |
| `SEARXNG_FORCE_OWNERSHIP` | `true`                | Force SearXNG file ownership on start (passed to the container as upstream's `FORCE_OWNERSHIP`) |
| `SEARXNG_UWSGI_THREADS` | `4`                    | SearXNG worker thread count (passed to the container as upstream's `UWSGI_THREADS`) |
| `CAMOUFOX_WS_URL`       | `ws://camoufox:9222/browser` | Playwright websocket endpoint (container-internal) |
| `CAMOUFOX_PORT`         | `9222`                   | Camoufox Playwright server port inside the container (compose-fixed; host publishing is off by default — see "Using Camoufox Directly") |
| `CAMOUFOX_MEM_LIMIT`    | `4g`                     | Camoufox container memory ceiling (not a reservation) |
| `CAMOUFOX_PIDS_LIMIT`   | `1024`                   | Camoufox container process/thread limit |
| `CAMOUFOX_SHM_SIZE`     | `4gb`                    | Browser shared memory (/dev/shm) size |
| `CAMOUFOX_NAV_DELAY`    | `400`                    | Post-navigation pause (ms) before extraction (crawl, SERP, and extract-mode pages; fetch mode skips it) |
| `BRIDGE_HOST`           | `0.0.0.0`                | Bridge listen address for standalone `python -m bridge.main` only (Compose fixes the internal host/port) |
| `BRIDGE_PORT`           | `8000`                   | Bridge listen port for standalone runs only; use `PORT_BRIDGE` for the published Compose port |
| `BRIDGE_CACHE_TTL`      | `300`                    | Scrape cache TTL (s) — repeat scrapes of the same URL skip the browser |
| `BRIDGE_CACHE_MAX`      | `100`                    | Max pages held in the scrape cache |
| `BRIDGE_CACHE_MAX_BYTES` | `26214400`              | Max serialized scrape-cache size (25 MiB) |
| `HTTP_FASTPATH` | `true`                   | Fetch static pages directly with a Chrome-shaped TLS stack (curl_cffi) before the browser; WAF challenges, JS-rendered shells and HTTP errors escalate to Camoufox. Named sessions always use the browser (cookieless fast path) |
| `HTTP_FASTPATH_TIMEOUT` | `15`                     | Fast-path HTTP timeout (s) |
| `HTTP_FASTPATH_IMPERSONATE` | `chrome`             | curl_cffi impersonation target (TLS/JA3 + HTTP/2 fingerprint shape) |
| `HTTP_FASTPATH_PROXY` | (unset)                    | Upstream proxy the egress guard uses for the HTTP fast-path listener only (traffic still passes the guard); overrides `EGRESS_PROXY` for that listener (unset = inherit it, else direct) |
| `SEARCH_PRIMARY` | `browser`                | First search transport: `browser` (Camoufox SERPs → SearXNG merge) or `searxng` (merge → bing → browser SERPs). Browser-first is robust against engine bot-walls; `searxng` is lower-latency where your IP isn't challenged |
| `SEARCH_MAX_SECONDS` | `75` | Overall search deadline, including browser queue waits (s); stages later in the chain may be cut off |
| `SEARCH_STAGE_SECONDS` | `20` | Per-provider search stage budget (s), within the overall deadline; caps `SERP_ENGINE_SECONDS`/cloud client timeouts |
| `SERP_ENGINE_SECONDS` | `12` | Per-browser-engine search budget (s); the browser stage can try up to three engines within `SEARCH_STAGE_SECONDS` |
| `SCRAPE_MAX_SECONDS` | `90` | Overall scrape deadline including transport fallbacks and slot waits (s); Jina/Exa only get the time left after the browser |
| `COMBINED_MAX_SECONDS` | `110` | Overall search-and-scrape HTTP deadline (s) |
| `SEARCH_CACHE_TTL` | `60` | Non-empty search-result cache lifetime (s), scoped to all query filters; `0` disables |
| `SEARCH_CACHE_MAX` | `100` | Maximum cached searches; full cloud page texts are excluded |
| `EGRESS_GUARD_TIMEOUT` | `30` | DNS-pinned proxy per-read timeout (s) |
| `EGRESS_GUARD_IDLE_TIMEOUT` | `300` | Close an egress tunnel after this many idle seconds; kept well above browser WAF waits so healthy tunnels are not cut mid-scrape |
| `SEARCH_FALLBACK_BING` | `false`                  | Insert a forced `!bing` SearXNG stage between the two transports (bing is registered but disabled for normal searches); default off — bing result quality proved useless |
| `SEARCH_FALLBACK_BROWSER` | `true`                | Allow the stealth-browser SERP stage at all (as primary or fallback) |
| `BROWSER_SEARCH_ENGINES` | `google,duckduckgo,duckduckgo lite` | Browser SERP engine order (first non-empty wins; engines tripping the empty-results circuit breaker are skipped for 10 min) |
| `CAMOUFOX_TIMEOUT`       | `60`                    | Browser navigation timeout (s) |
| `CAMOUFOX_NAV_WAIT`      | `domcontentloaded`      | Browser navigation wait condition |
| `CAMOUFOX_MAX_CONCURRENT_PAGES` | `3`              | Maximum concurrent browser pages |
| `HTTP_FASTPATH_MAX_CONCURRENT` | `6`             | Maximum concurrent shaped-TLS fast-path fetches (mirrors `CAMOUFOX_MAX_CONCURRENT_PAGES`, so a wide `/search_and_scrape` fan-out cannot open one curl session per result at once); `0` disables the bound |
| `CAMOUFOX_WAF_WAIT`      | `15`                    | Maximum WAF challenge wait (s) |
| `CAMOUFOX_ISOLATE_CONTEXTS` | `true`                | Isolate cookies/storage for each request |
| `CAMOUFOX_MAX_SESSIONS` | `16`                     | Max concurrent named sessions (login persistence) |
| `CAMOUFOX_PROXY_SERVER` | (unset)                  | Outbound proxy for all browser traffic (`http://`, `https://`, `socks5://`); overrides `EGRESS_PROXY` (unset = inherit it, else direct) |
| `CAMOUFOX_PROXY_USERNAME` / `_PASSWORD` | (unset)  | Proxy credentials (keep in `.env`) |
| `CAMOUFOX_PROXY_BYPASS` | (unset)                  | Standalone launcher only; Compose disables bypasses so browser traffic traverses the egress guard |
| `CAMOUFOX_GEOIP`        | `auto`                   | GeoIP-consistent fingerprints (timezone/locale/lat-lon matched to the proxy's egress IP); `auto` = on whenever a proxy is set |
| `CAMOUFOX_TIMEZONE`     | (auto-derived)           | Browser context timezone; unset = derived from the proxy's egress IP via ip-api.com (through the proxy, once) |
| `CRAWL_MAX_SECONDS`     | `1800`                   | Wall-clock budget per `/crawl` call (s); `0` = unlimited. Returns partial results when exhausted |
| `CAMOUFOX_WS_PATH`      | `browser`                | Path the Camoufox Playwright server listens on (compose-fixed) |
| `CAMOUFOX_MAX_CONNECTIONS` | `8`                   | Max concurrent Playwright websocket connections to the browser (compose-fixed) |
| `SSRF_DNS_CACHE_TTL`    | `60`                     | TTL (s) for cached SSRF DNS verdicts (`0` disables caching) |
| `JINA_ENABLED` | `false` | Optional [Jina AI](https://github.com/jina-ai/reader) last-resort fallbacks — when `true`, `s.jina.ai` (search) and `r.jina.ai` (scrape) only fire **after** SearXNG/browser search and the Camoufox browser have failed (WAF/anti-bot blocks) |
| `JINA_API_KEY` | (unset) | Bearer key from [jina.ai](https://jina.ai/?sui=apikey) — required for `s.jina.ai` (bills ≥10k tokens/request); raises `r.jina.ai` from 20 to 500 RPM |
| `JINA_SEARCH_FALLBACK` | `true` | Append the Jina search stage after every self-hosted search transport (implies `JINA_ENABLED`) |
| `JINA_SCRAPE_FALLBACK` | `true` | Use the Jina reader when the stealth browser cannot scrape a URL (implies `JINA_ENABLED`; never for named sessions) |
| `JINA_TIMEOUT` | `60` | Jina API timeout (s) — a search fetches ~5 full pages server-side |
| `JINA_PROXY` | `http://egress-guard:8082` in-stack | Egress proxy for Jina API calls; outside compose, unset = inherit `EGRESS_PROXY`, else direct |
| `JINA_READER_URL` | `https://r.jina.ai` | Reader endpoint — `https://eu.r.jina.ai` for EU residency, or a self-hosted OSS reader |
| `JINA_SEARCH_URL` | `https://s.jina.ai` | Search endpoint — `https://eu.s.jina.ai` for EU residency |
| `EXA_ENABLED` | `false` | Optional [Exa](https://exa.ai/) last-resort fallbacks — when `true`, api.exa.ai search/contents fire only **after** the Jina fallbacks (and every self-hosted transport) failed |
| `EXA_API_KEY` | (unset) | Key from [dashboard.exa.ai](https://dashboard.exa.ai/api-keys) — required (the Exa REST API has no anonymous tier) |
| `EXA_SEARCH_FALLBACK` | `true` | Append the Exa search stage after Jina (implies `EXA_ENABLED`) |
| `EXA_SCRAPE_FALLBACK` | `true` | Use the Exa contents API when the stealth browser *and* the Jina reader cannot scrape a URL (implies `EXA_ENABLED`; never for named sessions) |
| `EXA_TIMEOUT` | `60` | Exa API timeout (s) |
| `EXA_PROXY` | `http://egress-guard:8082` in-stack | Egress proxy for Exa API calls; outside compose, unset = inherit `EGRESS_PROXY`, else direct |
| `EXA_BASE_URL` | `https://api.exa.ai` | Exa API base URL override (corporate gateway / API mirror) |
| `EXA_MAX_CHARACTERS` | `10000` | Page-text characters per result requested from the API (search contents + `/contents`) |
| `CERAMIC_ENABLED` | `false` | Optional [Ceramic](https://ceramic.ai/) last-resort search fallback — when `true`, api.ceramic.ai fires only **after** the Exa fallback (and every self-hosted transport) failed; search-only (no contents endpoint) |
| `CERAMIC_API_KEY` | (unset) | Key from [platform.ceramic.ai](https://platform.ceramic.ai/keys) — required (the Ceramic API has no anonymous tier) |
| `CERAMIC_SEARCH_FALLBACK` | `true` | Append the Ceramic search stage after Exa (implies `CERAMIC_ENABLED`) |
| `CERAMIC_TIMEOUT` | `60` | Ceramic API timeout (s) |
| `CERAMIC_PROXY` | `http://egress-guard:8082` in-stack | Egress proxy for Ceramic API calls; outside compose, unset = inherit `EGRESS_PROXY`, else direct |
| `CERAMIC_BASE_URL` | `https://api.ceramic.ai` | Ceramic API base URL override (corporate gateway / API mirror) |
| `CERAMIC_DESCRIPTION_CHARS` | `1000` | Description characters per result requested from the API (1000-8000; only a 400-char snippet is kept) |
| `TINYFISH_ENABLED` | `false` | Optional [TinyFish](https://www.tinyfish.ai/) **free-tier** fallbacks — when `true`, api.search/fetch.tinyfish.ai fire after every self-hosted transport failed but **before** the paid Jina/Exa/Ceramic fallbacks (free transports are tried first) |
| `TINYFISH_API_KEY` | (unset) | Key from [agent.tinyfish.ai/api-keys](https://agent.tinyfish.ai/api-keys) — required (the TinyFish REST API has no anonymous tier; sent as `X-API-Key`) |
| `TINYFISH_SEARCH_FALLBACK` | `true` | Append the TinyFish search stage before the paid cloud fallbacks (implies `TINYFISH_ENABLED`) |
| `TINYFISH_SCRAPE_FALLBACK` | `true` | Use the TinyFish fetch API when the stealth browser cannot scrape a URL (implies `TINYFISH_ENABLED`; never for named sessions) |
| `TINYFISH_TIMEOUT` | `60` | TinyFish API timeout (s) |
| `TINYFISH_PROXY` | `http://egress-guard:8082` in-stack | Egress proxy for TinyFish API calls; outside compose, unset = inherit `EGRESS_PROXY`, else direct |
| `TINYFISH_SEARCH_URL` | `https://api.search.tinyfish.ai` | Search endpoint override (corporate gateway / API mirror) |
| `TINYFISH_FETCH_URL` | `https://api.fetch.tinyfish.ai` | Fetch endpoint override (corporate gateway / API mirror) |
| `LOG_LEVEL`             | `INFO`                   | Log level for the bridge and MCP services (`DEBUG`/`INFO`/`WARNING`/`ERROR`) |
| `HEALTHCHECK_INTERVAL` | `60s` | Container health probe interval; successful Bridge/MCP probe logs are suppressed, errors remain visible |
| `PORT_CAMOUFOX`         | `9223`                   | Host (loopback) port for the ws-camoufox container — only used when you manually re-enable its `ports:` entry in the compose file (off by default: the raw WS endpoint has no auth) |
| `CAMOUFOX_IMAGE_TAG`    | `local`                  | Tag of the locally built ws-camoufox image (`localhost/ws-camoufox:<tag>`); bump it after changing `camoufox/` so runtimes rebuild instead of reusing a stale `:local` image |
| `TZ`                    | `UTC`                    | Timezone inside the containers (compose passes it through; the browser fingerprint timezone is derived from the proxy exit — see `CAMOUFOX_TIMEZONE`) |
| `BRIDGE_URL`            | `http://bridge:8000`     | Bridge URL used by MCP (container-internal) |
| `BRIDGE_TIMEOUT` | `120` | MCP-to-Bridge HTTP timeout (s); keep above search/scrape/combined budgets |
| `MCP_CRAWL_TIMEOUT` | `1810` | MCP crawl timeout (s); keep above `CRAWL_MAX_SECONDS` |
| `PORT_SEARXNG`          | `8888`                   | Host port for SearXNG                |
| `PORT_BRIDGE`           | `8000`                   | Host port for Bridge REST API        |
| `PORT_MCP`              | `9100`                   | Host port for MCP server             |
| `MCP_API_KEY`           | (auto-generated)         | Bearer token for remote MCP clients (localhost bypasses auth) |
| `MCP_BIND_HOST`         | `127.0.0.1`              | Host address published for MCP; non-loopback requires `MCP_API_KEY` |
| `MCP_PUBLIC_BIND_HOST`  | (mirrors `MCP_BIND_HOST`) | The host address the server sees for itself, used only to decide whether `MCP_API_KEY` is mandatory at startup — startup fails hard when it is non-loopback and no key is set |
| `MCP_TRUST_LOCAL`       | `true`                   | Allow localhost/podman-forwarded clients to bypass bearer auth; set `false` (requires `MCP_API_KEY`) when a loopback reverse proxy fronts MCP |
| `MCP_TRUSTED_CIDRS`     | (auto-detected)          | Comma-separated CIDRs that bypass bearer auth; empty = loopback + this container /32 + the network gateway /32 + the bridge /32 (other services are not trusted). Set this explicitly for exposed deployments |
| `MCP_ALLOWED_HOSTS`     | (empty)                  | Extra `Host` header values accepted by the DNS-rebinding protection active while `MCP_BIND_HOST` is loopback (comma-separated; loopback hosts on any port are always accepted) |
| `MCP_MAX_SESSIONS`      | `128`                    | Max live MCP sessions/transports (`0` = unlimited); excess `initialize` requests get `503` |
| `MCP_SESSION_TTL`       | `1800`                   | Idle MCP session lifetime (s) before expiry (in-flight requests are never swept); keep above `MCP_CRAWL_TIMEOUT` |
| `MCP_RATE_LIMIT`        | `120`                    | Max MCP requests/min per client IP (`0` = unlimited) |
| `MCP_MAX_BODY`          | `1048576`                | Max MCP request body size (bytes)    |
| `MCP_ALLOWED_ORIGIN`    | `localhost`              | CORS allow-list for browser clients. `localhost` allows loopback hosts on any port; otherwise comma-separated exact origins (`scheme://host:port` — a bare hostname never matches); `*` allows any origin (refused without `MCP_API_KEY`; browser-originated requests always need the token when a key is set); empty disables CORS |
| `MCP_SNIPPET_CHARS`     | `300`                    | Search-result snippet length (chars) in MCP tool output |
| `MCP_CONTENT_CHARS`     | `5000`                   | Single-page scrape length (chars) in MCP tool output |
| `MCP_COMBINED_CHARS`    | `1200`                   | Per-result length (chars) in `search_and_scrape` MCP output |
| `MCP_PORT`              | `9100`                   | MCP listen port inside the container (compose-fixed; the host publishes it as `PORT_MCP`) |
| `MCP_LISTEN_HOST`       | `0.0.0.0`                | MCP listen address inside the container (compose-fixed — `MCP_BIND_HOST` controls the published host address) |
| `SEARXNG_BASE_URL`      | derived from `PORT_SEARXNG` | Base URL SearXNG advertises for its own links (compose-derived) |
| `APP_UID`               | `1000`                   | Host user UID for bridge/mcp containers |
| `APP_GID`               | `1000`                   | Host user GID for bridge/mcp containers |

### [SearXNG](https://docs.searxng.org/) Configuration

SearXNG is **disabled by default**. Normal searches use the browser, then
enabled TinyFish/Jina/Exa/Ceramic fallbacks, without any SearXNG requests. `/health` reports
`services.searxng: "off"` and its absence does not degrade stack health.
The SearXNG-backed Bing stage is disabled with it, even if its flag is true.

To enable it, set `SEARXNG_ENABLED=true` in `.env` and run:

```bash
make build && make up
```

`make up` selects the `searxng` Compose profile from `.env`; setting the flag
back to false and running `make up` stops existing SearXNG/Valkey containers
without deleting their data. `make down` handles both profiles. For direct
Compose commands, `.env` does not activate profiles automatically: use
`podman compose --profile searxng up -d` when enabling the provider.
Specialized/mixed categories, pagination, and `!bang` searches require
SearXNG and return a clear 400 error while it is disabled.

Search responses include `provider`, `fallback_used`, `attempts`, and
`filters_applied`. Browser searches with language/date/safe-search filters
use Google; DDG HTML/Lite are skipped because they cannot reliably enforce
those filters. Cloud search stages are likewise skipped when filters cannot
be enforced. Empty dated SearXNG searches never silently drop the date filter.
Mixed/specialized categories and paginated searches remain SearXNG-only.

At INFO level, Bridge logs timing for completed search and scrape stages,
for example `operation=scrape provider=tinyfish status=rejected seconds=0.420 req=abc123`.
Match `req` to the response's `X-Request-ID` header. Failed and rejected
stages are logged at WARNING level.
`rejected` means a cloud reader returned an HTTP error or unresolved challenge.
Search attempts distinguish healthy `empty` results from unavailable providers.
These timing records omit queries, URLs and exception messages.

SearXNG `/healthz` indicates process liveness, not usable engine results.
CAPTCHA, suspension, and timeout reasons are shown separately in search
diagnostics; shortening the 429 suspension does not fix CAPTCHA blocking.

Settings are rendered from `searxng/settings.template.yml` at container start,
pulling the engine-tuning values above from `.env`. Edit the template to:
- Enable/disable specific search engines
- Change default language or safe search level
- Add outgoing proxies

The rate-limiting / engine-suspension knobs are exposed as environment
variables (see the table above) — e.g. to fail over faster after a 429:

```bash
# In .env
SEARXNG_SUSPEND_TOO_MANY=60
```

Apply changes: `podman compose up -d --force-recreate searxng` (or `make up`)

### Camoufox Locale and Profile

The browser inherits the compose process' `TZ` value (set `TZ` in `.env` to
override it) — consistent locale/timezone matters for fingerprint coherence.

The profile is **ephemeral by design**: Playwright's `launchServer` cannot serve
a persistent context over a websocket, so each container start gets a throwaway
profile (cookies/storage do not survive a restart). The bridge's default
per-request context isolation works the same way. For login persistence across
scrape calls, use **named sessions** (see the bridge `POST /sessions` API and the
`create_session`/`delete_session`/`list_sessions` MCP tools).

uBlock Origin ships inside the Camoufox browser build — no extension init
machinery needed.

`make up`, `make rebuild`, and `make update` only create `.env` if it is
missing — they never modify an existing one. Refreshing is explicit: `make
init` adds missing everyday settings from the compact `.env.example` (while
preserving existing values, comments and overrides,
including `MCP_API_KEY`, so remote clients keep working across stack
updates). Pinned component versions are the one exception: a version key
like `SEARXNG_CHANNEL` always takes the template value, so version bumps
propagate to existing deployments (`make init` prints the old → new tag).
Run it after pulling stack changes if the compact template gained keys or a pinned
version moved. Delete `.env` only when you want a full secret rotation,
which invalidates the configured MCP bearer token:

```bash
rm -f .env
make clean
make update
```

### Browser engine: Camoufox (and why Fortress was removed)

The stack previously shipped **[Tilion Fortress](https://github.com/tiliondev/fortress)** (recompiled stealth Chromium over CDP). Upstream stopped shipping builds on 2026-07-15 (Chromium 150 vs current stable 151.x), so the unpatched browser was both a growing CVE liability and increasingly readable as outdated by version-database detectors. The last Fortress-based commit is tagged **`fortress-last`** (`git checkout fortress-last` to revisit it).

**[Camoufox](https://github.com/daijro/camoufox)** replaces it — an anti-detect Firefox fork whose fingerprint patches live at the C++ implementation level (same idea as Fortress, actively maintained, tracks current Firefox releases).

Upgrading from a Fortress-era stack? The old containers are no longer in the compose file, so `make down` can't remove them — clean them up once:

```bash
podman rm -f ws-fortress ws-ublock-init
podman volume rm web-scraping_fortress-profile
```

What to know:

- The `ws-camoufox` container pins the Camoucat package (`camoucat` 0.5.12, formerly Camoufox) **and** the browser build (`159.0-beta.48`, matching the package's `browser-pin.json` and paired with playwright 1.62.0) at image build time — nothing is downloaded at container start. The build installer syncs release metadata, selects the exact build, explicitly accepts its prerelease status, and rejects installed-version drift even if the upstream CLI exits successfully after an error. The GeoIP database is warmed at image build time and its mtime is pinned forward so the launcher never refreshes it at container start.
- **Playwright version parity is mandatory**: the bridge and the Camoufox image must run the same Playwright *minor* (the server rejects mismatched clients with HTTP 428). Both are pinned to 1.62.x because Camoucat 0.5.12 (`camoucore` 0.8.3) requires `playwright<1.63`. When Camoucat ships support for a newer Playwright, bump both pins together (see AGENTS.md).
- The browser is plain headless (`headless='virtual'`/Xvfb is not wired through Camoufox's server mode yet) and serves a **single browser instance with a fixed fingerprint**, with per-request context isolation.
- **No persistent profile in server mode**: Playwright's `launchServer` cannot serve a persistent context over a websocket, so cookies/storage do not survive a container restart. Use **named sessions** for login persistence across scrape calls.
- The websocket endpoint has no built-in token auth; it stays on the `internal` network and is **not published to the host** (a host publish would be reachable by any website you visit — WebSockets are CORS-exempt). Uncomment the service's `ports:` entry for debugging access; see "Using Camoufox Directly".
- uBlock Origin ships inside the Camoufox build (fetched with the browser at build time).
- Camoufox's remote-server mode is officially **experimental** upstream — it is nonetheless actively maintained and tracks current Firefox, which is exactly what Fortress stopped doing. If Camoufox ever stalls the way Fortress did, [Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright) (patched Playwright driving real Chrome) is the smallest-change fallback, and [curl_cffi](https://github.com/lexiforest/curl_cffi) complements non-JS targets.

### Outbound Proxy

One knob routes **all** stack egress — SearXNG engine requests, the Camoufox
browser, and the HTTP fast path — through a single proxy. Set `EGRESS_PROXY`
in `.env` and you're done; GeoIP-consistent fingerprints auto-enable on the
browser:

```bash
# in .env — the whole stack egresses through this proxy
EGRESS_PROXY=socks5://proxy-host:1080
```

For different exits per transport, the per-component knobs override it:
`SEARXNG_OUTGOING_PROXY` (engines), `CAMOUFOX_PROXY_SERVER` (browser),
`HTTP_FASTPATH_PROXY` (fast path). Setting `CAMOUFOX_PROXY_SERVER` routes
every page the browser fetches — scrapes, crawls, SERP searches,
subresources — through that proxy (HTTP or SOCKS5, credentials optional):

```bash
# in .env
CAMOUFOX_PROXY_SERVER=socks5://proxy-host:1080
CAMOUFOX_PROXY_USERNAME=
CAMOUFOX_PROXY_PASSWORD=
# Compose enforces guarded egress; proxy bypasses are disabled.
CAMOUFOX_GEOIP=auto                         # default
```

- `CAMOUFOX_GEOIP=auto` (the default) turns on **GeoIP-consistent
  fingerprints** whenever a proxy is configured: the browser's timezone,
  locale, and geolocation are matched to the *proxy's* egress IP — the
  lookup itself runs through the proxy. Without it, a proxy in one country
  with another country's timezone is a classic detection tell. Force with
  `true`/`false` (without a proxy, `true` matches the host IP).
- The GeoIP database is bundled in the image (warmed at build time); if a
  launch-time IP lookup fails, the container logs a warning and starts
  without geoip rather than crash-looping.
- **Context timezones**: Camoufox's server mode cannot apply its geo data to
  remotely created contexts, so the bridge derives the timezone itself —
  `ip-api.com` queried *through the proxy* once, then applied as
  `timezone_id` to every new context (override with `CAMOUFOX_TIMEZONE`,
  e.g. `Asia/Hong_Kong`). Verified: with the Hong Kong proxy the browser runs
  `Asia/Hong_Kong` instead of UTC.
- With `CAMOUFOX_PROXY_SERVER` only the browser's page requests use the
  proxy; with the stack-wide `EGRESS_PROXY`, SearXNG engine requests and the
  HTTP fast path egress through it too.
- Proxy quality is part of stealth: residential/mobile exits fare far better
  against Cloudflare/DataDome than datacenter ranges.

### Optional Jina AI last-resort fallbacks

The stack is self-hosted by design; [Jina AI](https://github.com/jina-ai/reader)'s hosted Reader/Search APIs are integrated as an **opt-in, last-resort** safety net for pages that defeat it:

- **Search** (`s.jina.ai`) — consulted only when SearXNG **and** the stealth-browser SERPs both returned nothing (and only for plain first-page general web searches, like the other fallbacks).
- **Scrape** (`r.jina.ai`) — consulted only when the Camoufox browser **cannot serve a page at all** (typically WAF / anti-bot hard blocks); rendering happens in Jina's cloud, which survives blocks that defeat both your IP and your browser. Never used for named sessions (login cookies must not touch a third-party fetch).

Enable it in `.env`:

```bash
JINA_ENABLED=true
JINA_API_KEY=jina_xxx        # from https://jina.ai/?sui=apikey
```

Cost model (verified 2026-09): the free key grants 10M tokens; `s.jina.ai` **requires** the key and bills a fixed ≥10k tokens per request, while `r.jina.ai` works keyless at 20 RPM/IP (500 RPM with the key). Failed Jina calls degrade back to the normal error paths — requests are never retried automatically, and 429s surface Jina's own `retryAfter`. Granular kill switches (`JINA_SEARCH_FALLBACK` / `JINA_SCRAPE_FALLBACK`), the timeout, an egress proxy, and self-host/EU endpoint overrides are in the env table above. `/health` reports the configured state under `services.jina` (`off` / `anonymous` / `ready`) without affecting the overall status.

The client (`bridge/bridge/jina_client.py`) implements just the two endpoints it needs; the full request/response surface lives upstream — see the [jina-ai/reader](https://github.com/jina-ai/reader) repo and the live specs at `r.jina.ai/openapi.json` / `s.jina.ai/openapi.json` (no API documents are vendored in this repo).

### Optional Exa (exa.ai) last-resort fallbacks

[Exa](https://exa.ai/)'s hosted search API (`api.exa.ai`) is integrated the same way as Jina — **opt-in, and even further down the chain**: when `EXA_ENABLED=true`, it fires only after the Jina fallbacks above (and every self-hosted transport) returned nothing:

- **Search** (`POST /search`) — neural/keyword web search whose results arrive with cleaned page text in the same call; the text is reused by `/search_and_scrape` instead of re-scraping, exactly like Jina's server-side reads.
- **Scrape** (`POST /contents`) — consulted only when the Camoufox browser **and** the Jina reader could not serve a URL; the page text is fetched in Exa's cloud. Never used for named sessions (login cookies must not touch a third-party fetch), and Exa never returns raw HTML — fetch mode degrades to the cleaned text.

Enable it in `.env`:

```bash
EXA_ENABLED=true
EXA_API_KEY=xxx              # from https://dashboard.exa.ai/api-keys
```

The REST API has **no anonymous tier**: without a key every call fails 401 before spending anything (`/health` reports the configured state under `services.exa` — `off` / `unconfigured` / `ready`), while `s.jina.ai`'s search would burn ≥10k tokens. Failed Exa calls degrade back to the normal error paths — requests are never retried automatically. Granular kill switches (`EXA_SEARCH_FALLBACK` / `EXA_SCRAPE_FALLBACK`), the timeout, an egress proxy, and a base-URL override are in the env table above.

The client (`bridge/bridge/exa_client.py`) implements just the two calls it needs (search with page text, contents for one URL) — the full surface lives upstream in the official SDK ([exa-labs/exa-js](https://github.com/exa-labs/exa-js)) and [docs.exa.ai](https://docs.exa.ai/) (nothing is vendored in this repo). The MCP server mirrors the same tools as `exa_search` / `exa_scrape` when enabled, comparable to [exa-mcp-server](https://github.com/exa-labs/exa-mcp-server)'s `web_search_exa` / `web_fetch_exa`.

### Optional Ceramic (ceramic.ai) last-resort search fallback

[Ceramic](https://ceramic.ai/)'s hosted Search API (`api.ceramic.ai/search`) is integrated the same way as Exa — **opt-in, and even further down the chain**: when `CERAMIC_ENABLED=true`, it fires only after the Exa fallback above (and every self-hosted transport) returned nothing. Ceramic is **search-only**: the API surface has no contents/reader endpoint, so it never joins the scrape chain.

Enable it in `.env`:

```bash
CERAMIC_ENABLED=true
CERAMIC_API_KEY=xxx              # from https://platform.ceramic.ai/keys
```

The API is credit-metered with **no anonymous tier**: without a key every call fails 401 before spending anything (`/health` reports the configured state under `services.ceramic` — `off` / `unconfigured` / `ready`). Failed Ceramic calls degrade back to the normal error paths — requests are never retried automatically; 429s surface the upstream `retry_after_seconds`. Granular kill switch (`CERAMIC_SEARCH_FALLBACK`), the timeout, an egress proxy, a base-URL override and the description length are in the env table above.

The client (`bridge/bridge/ceramic_client.py`) implements just the one call it needs (keyword search, 1–50 words, results carrying title/url/page-content snippet) — the full surface lives upstream at [docs.ceramic.ai](https://docs.ceramic.ai/) (nothing is vendored in this repo). The MCP server mirrors it as the `ceramic_search` tool when enabled.

### Optional TinyFish (tinyfish.ai) free-tier fallbacks

[TinyFish](https://www.tinyfish.ai/)'s hosted Search and Fetch APIs (`api.search.tinyfish.ai`, `api.fetch.tinyfish.ai`) are integrated like Jina/Exa — **opt-in, but free**: Search (12,000 queries/day, 30/min) and Fetch (1,000 URLs/day, 150/min) are free on every account, so when `TINYFISH_ENABLED=true` they stage **before** the paid Jina/Exa/Ceramic fallbacks (free transports are tried first). **Free tier only**: the wallet-metered TinyFish surfaces (agent automation, browser sessions, datasets, deep research, monitors) are deliberately not implemented — the stack can never spend wallet credits implicitly.

Enable it in `.env`:

```bash
TINYFISH_ENABLED=true
TINYFISH_API_KEY=xxx              # from https://agent.tinyfish.ai/api-keys
```

The REST APIs have **no anonymous tier**: without a key every call fails 401 before spending the daily allowance (`/health` reports the configured state under `services.tinyfish` — `off` / `unconfigured` / `ready`). Requests are never retried automatically; 429s surface the upstream `Retry-After` header. The Search API has no result-count parameter — results are sliced client-side. Granular kill switches (`TINYFISH_SEARCH_FALLBACK` / `TINYFISH_SCRAPE_FALLBACK`), the timeout, an egress proxy and endpoint overrides are in the env table above.

The client (`bridge/bridge/tinyfish_client.py`) implements just the two free calls it needs (keyword search; fetch for one URL returning markdown or semantic HTML) — the full surface lives upstream at [docs.tinyfish.ai](https://docs.tinyfish.ai/) (nothing is vendored in this repo). The MCP server mirrors them as the `tinyfish_search` / `tinyfish_scrape` tools when enabled.

## Security

### Network segmentation

The stack is split into two bridge networks:

| Network   | Services                | Exposure                        |
|-----------|-------------------------|---------------------------------|
| `internal`| Valkey, SearXNG, Camoufox | `127.0.0.1` only (localhost)  |
| `edge`    | Bridge, MCP             | Bridge `127.0.0.1`, MCP `127.0.0.1` by default |

- **Core services** (SearXNG, Camoufox, Valkey) bind to `127.0.0.1` — accessible only from the host, not the LAN.
- **MCP** is published on localhost by default. Set `MCP_BIND_HOST` to a non-loopback address for remote clients; a non-empty `MCP_API_KEY` is mandatory then.
- MCP sits on `edge` only. It can talk to Bridge but **cannot** reach SearXNG, Camoufox, or Valkey directly — compromise of MCP does not expose the core services.

### Least privilege

- Bridge and MCP run as non-root (`appuser`).
- Valkey and SearXNG drop all capabilities except `SETGID`/`SETUID`/`CHOWN`.
- Camoufox drops all capabilities except `SYS_CHROOT`: Firefox's content
  sandbox chroots each renderer into an empty directory. Without the capability
  every content process crashes (`Target crashed`) and the host kernel log fills
  with segfault lines.
- SearXNG is configured with `public_instance: false` and `limiter: false` (private, internal-only).

### MCP hardening

- **Session bounds** — MCP sessions are garbage-collected after `MCP_SESSION_TTL` seconds of inactivity (default 30 min) and capped by `MCP_MAX_SESSIONS` (default 128), so abandoned or abusive clients cannot leak memory or background tasks forever. In-flight requests are never swept. A client `DELETE /mcp` frees the session immediately, and only `initialize` requests can create sessions — headerless non-initialize requests are rejected with `400` instead of piling up orphan transports.
- **Per-IP rate limiting** — `MCP_RATE_LIMIT` (default 120/min per IP) throttles abusive clients on `/mcp` and `/health`; excess requests get `429`. Set `0` to disable.
- **Request body limit** — requests larger than `MCP_MAX_BODY` (default 1 MB) are rejected with `413`.
- **Local-first authentication** — loopback, the network gateway (host-published ports) and the bridge container may use the trusted local path; other services on the runtime network must present the token (relevant on the Apple runtime, where every service shares one network). A non-loopback `MCP_BIND_HOST` requires a non-empty `MCP_API_KEY`; `make init` generates one. Requests carrying an `Origin` header or `X-Forwarded-For`/`Forwarded` always require the bearer token, and `MCP_TRUST_LOCAL=false` disables the local bypass entirely. Use that when a loopback reverse proxy fronts MCP, otherwise the proxy's source address makes every remote client look local. With a loopback bind, incoming `Host`/`Origin` values are additionally validated against the loopback hostnames (extend via `MCP_ALLOWED_HOSTS`).
- **Auth failures are logged** — every rejected request logs the client address, so "why can't my client connect" is answerable from `podman compose logs mcp`.
- **Log redaction** — tool arguments with embedded credentials (`user:pass@`, `?token=`, `?key=`...) are masked in logs.
- **Configurable CORS** — `MCP_ALLOWED_ORIGIN=localhost` allows browser clients from `localhost`, `127.0.0.1`, and `::1` on any port. Otherwise set a comma-separated list of exact origins (`scheme://host:port`, e.g. `http://myhost:8184` — a bare hostname never matches, since the browser's `Origin` header always includes the scheme), or `*` to reflect any origin. Empty disables CORS. Note that CORS **cannot be skipped for key-authenticated requests**: browser clients sending an `Authorization` header trigger a CORS preflight (`OPTIONS`), and the preflight never carries the key, so the server cannot distinguish authorized from unauthorized cross-origin calls at that point — the origin must be allowed either way. A "Failed to fetch" browser error with a working `curl` is the classic symptom of a CORS mismatch, not an auth failure. `*` is only honored when `MCP_API_KEY` is set. Browser-originated requests (`Origin` present) always need the bearer token when a key is set, even from loopback, so a website cannot use a local unauthenticated MCP server just because the source address is trusted. Debug with: `curl -i -X OPTIONS http://<host>:9100/mcp -H "Origin: <your-origin>" -H "Access-Control-Request-Method: POST" -H "Access-Control-Request-Headers: authorization,content-type"` and check for an `Access-Control-Allow-Origin` response header.
- **Request IDs** — every MCP request gets a short `req=...` log tag (also echoed in error bodies), and the bridge logs one per REST call with an `X-Request-ID` response header, so a failing agent call can be traced across the stack.
- **Known limitation: no TLS.** The MCP endpoint serves plain HTTP (a valid trusted certificate requires operational setup, which this project deliberately avoids). For exposure beyond a trusted LAN, terminate TLS in front of `:9100` with a reverse proxy (e.g. Caddy or Traefik with automatic HTTPS) and send the bearer token over that connection. Because a local proxy connects from loopback, set `MCP_TRUST_LOCAL=false` (or make the proxy forward `X-Forwarded-For`) so remote clients still need the token.

### SSRF protection

The bridge validates all URLs passed to `/scrape`, `/crawl`, and `/search_and_scrape` — requests to private/internal networks are rejected with `403`, and hosts that cannot be resolved at validation time are rejected outright. Browser redirects and subresource requests are checked again, while crawls remain same-origin and public-only.

Compose routes browser and HTTP-fast-path connections through `ws-egress-guard`
(internal ports 8081 and 8082). It freshly resolves every destination, rejects
non-global addresses (including CGNAT), and connects to validated IPs. Optional
upstream proxies receive the validated IP in CONNECT/SOCKS requests, avoiding
target-host re-resolution. TLS remains end-to-end. Browser proxy bypasses are
disabled. Direct standalone HTTP fast-path requests pin DNS with curl's
`RESOLVE`; standalone deployments using other proxies must provide equivalent
connection-time enforcement.

The guard is a forward proxy, not a network fence: services are configured to
use it, but the Compose `internal` network still has normal outbound NAT. A
compromised container can bypass the guard with raw sockets. If your threat
model includes container compromise, add a separate egress network for the
guard and mark the `internal` network `internal: true` (and route SearXNG
through the guard as well).

### Project Structure

```
web-scraping/
├── Makefile                    # build, run, test targets
├── podman-compose.yml          # 6 services: valkey, egress-guard, searxng, camoufox, bridge, mcp
├── .env.example                # environment variable template
├── .env.advanced.example       # optional tuning reference; copy individual overrides
├── opencode.jsonc.example      # MCP config template (copy to opencode.jsonc)
├── scripts/
│   ├── doctor.sh               # make doctor — setup diagnostics
│   └── init.py                 # portable .env initialization
├── .github/workflows/ci.yml    # unit tests on every push
├── searxng/
│   ├── settings.template.yml   # SearXNG config template (focused engine set)
│   ├── render_settings.py      # renders template -> settings.yml from .env
│   └── limiter.toml            # rate limiter config
├── searxng-entrypoint.sh       # renders settings, then runs upstream entrypoint
├── camoufox/
│   ├── Dockerfile              # Python 3.12 + camoucat 0.5.12 + browser build (pinned)
│   ├── install_browser.py      # installs and verifies the pinned browser build
│   └── launcher.py             # launches the Playwright websocket server
├── bridge/
│   ├── Dockerfile              # Python 3.12 + FastAPI + Playwright
│   ├── pyproject.toml          # dependencies
│   ├── tests/                  # unit tests (make test-unit / CI)
│   └── bridge/
│       ├── __init__.py
│       ├── main.py             # FastAPI REST API
│       ├── searxng_client.py   # SearXNG JSON API client
│       ├── browser_client.py   # Camoufox client (Playwright websocket)
│       ├── http_client.py      # HTTP fast path (curl_cffi, shaped TLS)
│       ├── egress_guard.py     # DNS-pinned forward proxy (8081/8082)
│       ├── search_results.py   # destination normalization + SERP parsing
│       ├── logging_utils.py    # credential-safe log filter
│       ├── jina_client.py      # optional Jina AI last-resort transports
│       ├── exa_client.py       # optional Exa (exa.ai) last-resort transports
│       ├── ceramic_client.py   # optional Ceramic search-only fallback
│       ├── tinyfish_client.py  # optional TinyFish free-tier search+fetch fallback
│       └── ssrf.py             # shared SSRF guard (edge + browser-side)
└── mcp/
    ├── Dockerfile              # Python 3.12 + mcp + httpx (lightweight)
    ├── requirements.txt        # mcp, httpx, starlette, uvicorn
    ├── tests/                  # unit tests (make test-unit / CI)
    └── server.py               # Streamable HTTP MCP server (calls bridge REST API)
```

## Commands

### Makefile (recommended)

```bash
make init      # Create/refresh .env (preserves values incl. API keys; updates pinned versions)
make init-preview # Preview changes without writing files or exposing secrets
make init-compact # Back up and remove redundant advanced defaults from .env
make up        # Start all services
make build     # Build images
make test      # Unit + integration tests
make test-unit # Unit tests only (pytest inside bridge/mcp containers)
make test-scrape # Scrape smoke test through the bridge (example.com)
make test-search # Live engine/provider diagnostic; empty Bridge results fail
make doctor    # Diagnose common setup problems
make logs      # Follow logs
make rebuild   # Build first; restart only after the build succeeds
make update    # Pull latest images, rebuild custom images, restart
               # Also refreshes the Python 3.12-slim build base
make down      # Stop services
make clean     # Stop, remove volumes, prune images
make help      # Show all targets (also runs with no argument)
```

### Podman Compose (manual)

```bash
# Start everything
podman compose up -d

# View logs
podman compose logs -f bridge
podman compose logs -f mcp
podman compose logs -f searxng
podman compose logs -f camoufox

# Stop
podman compose down

# Rebuild the bridge after code changes
podman compose up -d --build bridge

# Rebuild the MCP server after code changes
podman compose up -d --build mcp

# Update SearXNG
podman compose pull searxng && podman compose up -d searxng

# Rebuild the browser image after changing its pin
podman compose build camoufox && podman compose up -d camoufox
```

## How It Works

1. **Search**: The bridge queries the configured provider chain. By default (`SEARCH_PRIMARY=browser`) it scrapes real browser SERPs (Google → DuckDuckGo → DuckDuckGo Lite) first; with `SEARCH_PRIMARY=searxng` (and `SEARXNG_ENABLED=true`), SearXNG's `/search?format=json` merge runs first instead. Opt-in TinyFish/Jina/Exa/Ceramic stages run only after the self-hosted transports return nothing (TinyFish is free tier, so it stages before the paid providers).

2. **Scrape**: The bridge connects to [Camoufox](https://github.com/daijro/camoufox) over Playwright's websocket protocol (`ws://camoufox:9222/browser`). Camoufox is a patched [Firefox](https://www.mozilla.org/firefox/) fork that corrects the browser fingerprint at the C++ level (fonts, WebRTC, screen, navigator properties — not via detectable JS injection), so bot detectors ([Cloudflare](https://www.cloudflare.com/), [DataDome](https://datadome.co/), [PerimeterX](https://www.perimeterx.com/), [Akamai](https://www.akamai.com/)) read it as a normal Firefox install. The [Playwright](https://playwright.dev/) client drives the browser to fetch/extract pages.

3. **Search + Scrape**: The Exa-style combined endpoint runs the same provider chain, then scrapes each result URL through the cheapest available transport concurrently — giving you search results with full page content in one call.

## Troubleshooting

### SearXNG returns 403 on JSON API

Ensure `json` is in the `search.formats` list in `searxng/settings.template.yml` (it is by default in this config). Recreate: `podman compose up -d --force-recreate searxng`.

### MCP client gets 401

The server logs each rejected request with the client address (`podman compose logs mcp`). Check that:
1. Your client sends `Authorization: Bearer <MCP_API_KEY>` (see `.env`).
2. The client isn't on a different subnet than the server — only localhost and the podman-forwarded subnet bypass auth.
3. `make init` was run, so the key isn't the placeholder.

### MCP client gets 429

Per-IP rate limit exceeded (`MCP_RATE_LIMIT`, default 120/min). Raise it in `.env` and recreate the mcp container, or check whether something is hammering the endpoint.

### MCP client gets "Session not found or expired"

Sessions are dropped after `MCP_SESSION_TTL` seconds of inactivity (default 30 min), when `MCP_MAX_SESSIONS` is reached for new sessions, or on a server restart. MCP clients reconnect automatically with a new session — if yours doesn't, restart it or reduce the TTL.

### Correlating a failing call across logs

Both services tag requests with short IDs:
- bridge logs `req=abc12345 GET /search -> 502` and echoes `X-Request-ID: abc12345` in the response.
- mcp logs its own `req=...` per MCP request, and each bridge REST call it makes is logged as `bridge req=abc12345 GET /search` — that ID is the header the bridge receives.

Grep both services for the bridge-side ID to trace a failure: `podman compose logs bridge mcp | grep abc12345`.

### Scrape results look stale

The bridge caches scrape results for `BRIDGE_CACHE_TTL` (default 300 s, up to `BRIDGE_CACHE_MAX` pages) — a repeated scrape of the same URL within the TTL is served from memory and flagged with `"cached": true`. Set `BRIDGE_CACHE_TTL=0` and recreate the bridge to disable caching.

### Camoufox container won't start

The image build downloads the browser build (~1.2 GB) at build time — first `make build` takes a while. Check: `podman compose logs camoufox`. If the server log shows `Websocket endpoint: ws://0.0.0.0:9222/browser`, the browser is up.

### Scraping still blocked

Remaining blocks are commonly caused by target-site policy or IP reputation. The stack does not provide a proxy or CAPTCHA-solver integration; configure those outside this project if required.

### Bridge can't connect to Camoufox

Check the container is healthy: `podman ps` (ws-camoufox should be `healthy`) and `podman logs ws-camoufox` (expect `Websocket endpoint: ws://0.0.0.0:9222/browser`). The bridge health probe is a plain TCP connect to the websocket port; `curl http://localhost:8000/health` shows the browser status. Also confirm your Playwright client minor version matches the server's (1.62.x) — mismatched clients are rejected with HTTP 428.

### Port conflicts

Change the host port mappings in `podman-compose.yml`:
```yaml
ports:
  - "127.0.0.1:9088:8080"   # SearXNG
  - "127.0.0.1:9223:9222"   # Camoufox (only if you manually enable its `ports:` entry)
  - "127.0.0.1:9000:8000"   # Bridge
```

## License

This stack combines:
- **SearXNG** — AGPL-3.0
- **Camoufox** — MPL-2.0
- **Bridge + MCP** (this repo's own code) — [MITNC-1.0](https://github.com/the-shop/mitnc) (MIT + NO CLAUDE), see [LICENSE](LICENSE)

Historical note: the original engine, [Tilion Fortress](https://github.com/tiliondev/fortress) (BSD-3-Clause), shipped through commit tag `fortress-last`.
