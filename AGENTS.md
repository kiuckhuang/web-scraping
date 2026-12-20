# AGENTS.md — web-scraping stack

Guidance for coding agents working in this repo. Read the README first for the
architecture (SearXNG + Camoufox + Bridge + MCP over Podman Compose); this file
covers the conventions and non-obvious decisions you must not regress.

## Commands

- `make init && make up && make test` — full setup + verification.
- `make test-unit` — unit tests. Runs **inside the containers** when the stack
  is up (tests the deployed images), otherwise in a host `.venv` (tests the
  working tree, same as CI). After editing Python code without rebuilding,
  either `make rebuild` first or run tests with the stack down.
- `ruff check .` — lint (config in root `pyproject.toml`; line-length 120,
  rules E/W/F/I/UP, E501 ignored).
- CI (`.github/workflows/ci.yml`) = ruff + host-venv unit tests + compose
  config validation + image builds. Keep local behavior aligned with CI.

## Testing conventions

- All unit tests are **network-free**. Mock DNS with
  `monkeypatch.setattr(socket, "getaddrinfo", ...)` (see `bridge/tests`).
- Bridge tests import `bridge.main` / `bridge.browser_client`; mcp tests
  insert `mcp/` into `sys.path` and import `server` directly (the mcp service
  is a single module, not a package).
- Mutate module-level config in tests via `monkeypatch.setattr`, never by
  assigning module globals with try/finally.
- Never assert deployment-dependent config values (e.g. `CAMOUFOX_TIMEOUT`,
  `MCP_RATE_LIMIT`) — container tests run against the deployed image, whose
  `.env` may differ from CI. Assert the wiring (`value == module.ATTR`) or
  monkeypatch explicitly.
- Async code is driven with explicit `asyncio.run(...)` in tests (no
  pytest-asyncio dependency).

## Non-obvious design decisions (do not regress)

1. **Pinned dependencies with CVE comments** — `starlette`, `pyjwt`,
   `uvicorn` are pinned beyond what upstream lower bounds require. Keep the
   pins and their rationale comments; when bumping, update the comment.
2. **Pinned image tags** — `searxng/searxng` and `valkey` are pinned
   deliberately (no floating `:latest`); the camoufox image pins both the
   camoufox package and the browser build as Dockerfile ARGs. Bump via
   `SEARXNG_CHANNEL` in `.env.example` **and** `.env.advanced.example` **and**
   the compose default **and** the README env table — all must stay in sync.
3. **Camoufox is the only browser engine** (since the fortress-last tag;
   Fortress upstream stopped shipping builds 2026-07-15). Do not reintroduce
   a second engine or an engine-selection env var without a real need — the
   client is `bridge/bridge/browser_client.py`, connecting over Playwright's
   websocket protocol (`firefox.connect`), NOT CDP. The Chromium CDP
   Host-header workaround is gone with CDP — don't reinvent it.
4. **Playwright client/server version parity (Camoufox/Camoucat)** —
   Playwright's remote protocol enforces *minor*-version parity (the server
   rejects mismatched clients with HTTP 428), and the camoufox image's driver
   is pinned by camoucat 0.5.12 (`camoucore` 0.8.3) to playwright 1.62.x.
   `bridge/pyproject.toml` therefore pins `playwright==1.62.0`. Bump the
   bridge pin and the camoufox Dockerfile pin **together**, and only once
   Camoucat upstream supports the new minor.
5. **SSRF defense in depth** — URLs are validated at the bridge edge
   (`_validate_public_url`), again per search-result URL, and again inside the
   browser (`_guard_request` intercepts redirects/subresources). Unresolvable
   hosts are *rejected*, not passed through (DNS-rebinding defense). Any new
   endpoint that fetches a URL must go through the same validator.
6. **MCP auth model** — loopback, the network gateway (host-published ports are
   SNATed to it) and the bridge container address bypass bearer auth
   (`_get_trusted_cidrs`); the whole runtime subnet is *not* trusted (on the
   Apple runtime every service shares one network, so a compromised container
   must not inherit the local bypass). A non-loopback `MCP_BIND_HOST` without
   `MCP_API_KEY` is a hard startup error, and while the published bind is
   loopback the SDK's Host/Origin validation is enabled (extend with
   `MCP_ALLOWED_HOSTS`). Requests carrying an `Origin` header
   or `X-Forwarded-For`/`Forwarded` always require the token (so a website
   cannot use a loopback MCP server, and a loopback TLS proxy cannot make
   remote clients look local). `MCP_TRUST_LOCAL=false` disables the bypass
   entirely. Keep these protections.
7. **SearXNG settings are rendered at container start** from
   `searxng/settings.template.yml` + env overrides (`render_settings.py`,
   `searxng-entrypoint.sh`). The `/etc/searxng/settings.yml` mount is a
   *placeholder* for the upstream entrypoint's existence check; the real config
   is `/tmp/searxng-settings.yml` via `SEARXNG_SETTINGS_PATH`.
8. **Log redaction** — MCP logs tool args through `_redact_args()` (masks
   `user:pass@` and `?token=`/`?key=` etc.). Route any new logged user input
   through it.
9. **Browser profile is ephemeral by design** — Playwright's `launchServer`
   cannot serve a persistent context over websocket, so there is no profile
   volume. Login persistence across scrape calls is provided by named
   sessions (`bridge/bridge/browser_client.py` + `POST /sessions`), which are
   bounded by `CAMOUFOX_MAX_SESSIONS` and die with the browser connection.
   Cookies are seeded through `POST /sessions/{name}/cookies`; external
   Playwright clients cannot address a bridge-created named context by name.
10. **Proxy + GeoIP** — browser egress is configured via `CAMOUFOX_PROXY_*`
    env in the ws-camoufox container (never per-scrape). The GeoIP database
    is warmed at image build time (`camoucat[geoip]` + `download_mmdb()` in
    the Dockerfile), and its mtime is pinned forward in the image so
    camoucore's weekly auto-refresh never downloads at container start.
    `CAMOUFOX_GEOIP` auto-enables with a proxy; the launcher retries once
    without geoip if the launch-time IP lookup fails, so a flaky lookup cannot
    crash-loop.
11. **Jina AI is opt-in and last-resort** — `JINA_ENABLED=false` by default;
    when enabled, `s.jina.ai` (search) only fires after the enabled SearXNG/browser
    SERPs return nothing, and `r.jina.ai` (scrape) only after the Camoufox
    browser fails (WAF/anti-bot hard blocks — never for named sessions). It
    is a paid third-party API (key in `.env`, ≥10k tokens per search):
    do not flip the default, reorder the chains to put Jina earlier, or add
    automatic retries — 429s surface Jina's `retryAfter` instead. The client
    is `bridge/bridge/jina_client.py`; `/jina_search` and `/jina_scrape` are
    the explicit endpoints (SSRF-validated like every URL-fetching endpoint).
    (With the TinyFish free-tier stage enabled it stages directly above Jina —
    see item 17.)
12. **Exa is opt-in and stages strictly after Jina** — `EXA_ENABLED=false` by
    default; when enabled, `api.exa.ai` (search + contents) fires only after
    the Jina fallbacks directly above it in both chains (search:
    SearXNG/browser → Jina → Exa; scrape: browser → Jina → Exa). It is a paid
    third-party API whose REST surface requires a key (no anonymous tier —
    `/health` reports `unconfigured` when `EXA_API_KEY` is missing): do not
    flip the default, reorder the chains to put Exa before Jina, or add
    automatic retries. Exa returns cleaned page text only (never raw HTML).
    The client is `bridge/bridge/exa_client.py`; `/exa_search` and
    `/exa_scrape` are the explicit endpoints (SSRF-validated like every
    URL-fetching endpoint).
13. **Connection-time egress enforcement** — Compose routes browser and HTTP
    fast-path traffic through `ws-egress-guard` (8081/8082). It freshly resolves
    destinations, rejects non-global IPs, and connects/passes validated IPs to
    upstream proxies. Keep proxy bypasses disabled in Compose; URL validation
    alone (especially cached DNS verdicts) does not prevent DNS rebinding.
14. **SearXNG is optional and off by default** — `SEARXNG_ENABLED=false` removes
    both SearXNG and its Bing stage from search routing and health probes.
    SearXNG/Valkey use the `searxng` Compose profile; `scripts/compose.py`
    selects it for Make targets from `.env`. Do not restore mandatory Bridge
    dependencies on these services. Specialized categories, pagination and
    bang queries fail explicitly when disabled instead of dropping semantics.
15. **Ceramic is opt-in, stages strictly after Exa, and search-only** —
    `CERAMIC_ENABLED=false` by default; when enabled, `api.ceramic.ai/search`
    fires only after the Exa fallback (search chain: SearXNG/browser SERPs →
    TinyFish → Jina → Exa → Ceramic). It is a credit-metered paid API with no
    anonymous tier: do not flip the default, reorder the chain to put Ceramic
    before Exa, or add automatic retries. The API has **no contents/reader
    endpoint** — Ceramic must never join the scrape chain or gain a scrape
    tool. The client is `bridge/bridge/ceramic_client.py`; `/ceramic_search`
    is the explicit endpoint.
16. **Camoufox keeps exactly one capability: `CAP_SYS_CHROOT`** — every service
    uses `cap_drop: ALL`, but Firefox's content-process sandbox launches a
    chroot helper that chroots renderers into an empty directory. Without the
    capability the sandbox logs `chroot: EPERM`, each content process dies with
    SIGSEGV (host `dmesg` fills with segfault lines), and `new_page()` fails
    with `Target crashed` (searches silently fall through to Jina). Keep
    `cap_add: [SYS_CHROOT]` on the camoufox service and nothing else; guarded by
    `tests/test_operations.py`.
17. **TinyFish is opt-in, FREE-tier only, and stages before the paid fallbacks** —
    `TINYFISH_ENABLED=false` by default; when enabled, TinyFish's Search and
    Fetch APIs (`api.search.tinyfish.ai`, `api.fetch.tinyfish.ai`) fire after
    every self-hosted transport failed but **before** the paid Jina/Exa/
    Ceramic fallbacks — free transports are tried first. They are free on
    every account (12k searches/day, 1k fetches/day); **implement only the
    free-tier surfaces** — the wallet-metered TinyFish products (agent
    automation, browser sessions, datasets, deep research, monitors) must
    never gain bridge endpoints, MCP tools, or client methods, so the stack
    can never spend wallet credits implicitly. The REST APIs have no
    anonymous tier (key as `X-API-Key`, not Bearer) and no result-count
    parameter on search (sliced client-side); requests are never retried
    automatically; 429s surface the upstream `Retry-After` header. The
    client is `bridge/bridge/tinyfish_client.py`; `/tinyfish_search` and
    `/tinyfish_scrape` are the explicit endpoints (the scrape side is
    SSRF-validated and cookieless, like every URL-fetching endpoint).
18. **Apple container is a supported runtime, not a fork of the compose file** —
    `make CONTAINER=container ...` routes Compose targets through
    `scripts/apple_compose.py`, which translates `podman-compose.yml` into
    native `container` CLI calls (Apple container has no compose engine, no
    healthchecks, no restart policies). Two invariants: (a) every egress-guard
    hostname must resolve on all three runtimes. Single-level compose refs
    (camoufox proxy, HTTP fast path) stay parameterized as
    `${EGRESS_GUARD_HOST:-egress-guard}`. The provider-proxy lines
    (JINA/EXA/CERAMIC/TINYFISH_PROXY) keep their per-provider override knob
    but inline the bare `egress-guard` hostname in the default — compose
    cannot expand a variable reference nested inside another's default (both
    docker compose and podman-compose leak the literal, breaking httpx). The
    bare hostname is reachable everywhere: docker/podman resolve the service
    name, and the Apple adapter DNS-qualifies it via `qualify_url()` (bare
    single-label names never reach Apple's embedded DNS; the adapter never
    set `EGRESS_GUARD_HOST`). Don't reintroduce nested interpolation, and
    don't "restore" the parameterized form on the provider defaults.
    (b) The adapter is the only place that knows about the Apple runtime —
    keep Makefile runtime differences in the `ifeq ($(CONTAINER),container)`
    block. Runtime selection is auto-detected (podman on Linux/CI; Apple
    container on macOS when its CLI exists) with explicit `CONTAINER=` wins —
    don't hardcode a runtime. Documented divergences, all confined to the
    adapter: services share the `default` network (no internal/edge
    segmentation); no restart policies, `pids_limit` or `security_opt`; bare
    service hostnames only resolve with a registered DNS domain, so `up`
    falls back to injecting container IPs and recreating containers on every
    start; Apple named volumes start empty and root-owned (no image-content
    seeding like podman), so the adapter grants valkey CAP_CHOWN for its
    entrypoint's /data chown and normalizes each named volume's ext4
    `lost+found` (chmod 755 via a throwaway container) — without that, the
    valkey entrypoint's `find . ! -user valkey` cannot read the directory on
    the second start and aborts under `set -e`; string commands are
    shlex-split like compose (`_as_args`).
19. **The Camoufox Playwright websocket is NOT host-published by default** —
    the raw WS endpoint has no token auth and WebSockets are exempt from
    CORS, so a host publish would let any website the user visits drive the
    browser (and read named-session login contexts) from the victim's own
    browser. The compose `camoufox` service keeps its `ports:` entry
    commented out; the Bridge reaches it over the internal network. Don't
    re-add a host publish without an auth/Origin story (README "Using
    Camoufox Directly" documents the manual opt-in for debugging).
20. **The Bridge is a loopback-only API** — `reject_foreign_origin` middleware
    in `bridge/bridge/main.py` rejects requests carrying a non-loopback
    `Origin` (cross-site fetch/form CSRF) or an `image`/`script`/`css`
    `Sec-Fetch-Dest` (silent subresource embeds of GET endpoints like
    `/crawl`); header-less CLI/MCP clients and loopback-origin local UIs pass.
    Keep it. Related: the compose bridge healthcheck gates on
    `services.browser == "up"` (not `/health` `status == "ok"`) so a degraded
    SearXNG — an optional transport — cannot block `mcp` (which
    `depends_on: bridge: service_healthy`) from ever starting.
21. **Cross-file pins are enforced by `tests/test_pin_sync.py`** — the
    Playwright pin (bridge `pyproject.toml` ↔ camoufox `Dockerfile`), the
    PyYAML pin (bridge ↔ `scripts/apple_compose.py`), the Python base image
    (three Dockerfiles ↔ Makefile `update`), and the pytest pin must not
    drift. Bump them together; the test fails on drift.

## Style

- Python 3.12 target, `from __future__ import annotations`, type hints
  throughout, stdlib-first (no Starlette in mcp — it's a raw ASGI app).
- Environment-variable knobs for anything operational; everyday settings go
  in compact `.env.example`, tuning defaults in `.env.advanced.example`, and
  every knob in the README env table. `make init` preserves existing values
  and comments; only VERSIONED image pins update. Compaction is explicit,
  backs up secrets privately, and must retain keys, flags and custom overrides.
- Secrets are generated by `scripts/init.py` (`make init`); never commit `.env`.
