# =============================================================================
#  Makefile — automated build, run, test for web-scraping stack
#
#  Quick start:
#    make init      # create or refresh .env (existing values preserved)
#    make up        # start all services
#    make           # show this help
# =============================================================================

# Runtime selection: podman on Linux (and CI); Apple `container` on macOS when
# its CLI is available. An explicit override always wins:
#   make CONTAINER=podman up      # force podman (needs the podman machine)
#   make CONTAINER=container up   # force Apple container
UNAME := $(shell uname -s)
ifeq ($(UNAME),Darwin)
APPLE_CONTAINER_BIN := $(shell command -v container 2>/dev/null || { test -x "$(HOME)/github/container/bin/container" && echo "$(HOME)/github/container/bin/container"; })
ifneq ($(APPLE_CONTAINER_BIN),)
CONTAINER ?= container
else
CONTAINER ?= podman
endif
else
CONTAINER ?= podman
endif
COMPOSE := python3 scripts/compose.py --runtime $(CONTAINER)

# Runtime-specific invocations used outside Compose. The Apple container CLI
# has no compose/ps/exec/pull surface compatible with podman's, so
# scripts/apple_compose.py (which drives `container` natively) fills the gaps.
ifeq ($(CONTAINER),container)
PS_NAMES := python3 scripts/apple_compose.py ps
EXEC_SVC := python3 scripts/apple_compose.py exec
PULL_IMAGE := python3 scripts/apple_compose.py pull-image
PRUNE := python3 scripts/apple_compose.py prune
else
PS_NAMES := $(CONTAINER) ps --format '{{.Names}}'
EXEC_SVC := $(CONTAINER) compose -f podman-compose.yml exec -T
PULL_IMAGE := $(CONTAINER) pull
PRUNE := $(CONTAINER) system prune -f
endif

.PHONY: all init init-preview init-compact ensure-env build up down logs test test-unit test-unit-host test-scrape test-search doctor rebuild clean update help

all: help

help:
	@echo "Usage: make <target>"
	@echo ""
	@echo "Targets:"
	@echo "  init      — Create compact .env or refresh image pins; preserve keys, flags, overrides and comments"
	@echo "  init-preview — Preview init changes without writing files or printing secrets"
	@echo "  init-compact — Back up and simplify .env; remove redundant tuning defaults, preserve keys/flags/overrides"
	@echo "  build     — Build bridge and mcp images"
	@echo "  up        — Start all services (runtime auto-selected: podman on Linux, Apple container on macOS; override with CONTAINER=)"
	@echo "  down      — Stop all services"
	@echo "  logs      — Follow logs from all services"
	@echo "  test      — Unit tests + integration tests (health checks + API smoke tests)"
	@echo "  test-unit — Unit tests only (in containers if the stack is up, else a host venv like CI)"
	@echo "  test-scrape — Scrape smoke test through the bridge (example.com)"
	@echo "  test-search — Live SearXNG/bridge diagnostic (QUERY='your query' optional)"
	@echo "  doctor    — Diagnose common setup problems"
	@echo "  rebuild   — Stop, clean caches, rebuild and start"
	@echo "  update    — Pull latest images, rebuild custom images, restart"
	@echo "  clean     — Stop, remove volumes, prune unused images"
	@echo ""
	@echo "Quick start:"
	@echo "  make init && make up"

init:
	@python3 scripts/init.py
	@echo "environment ready"

init-preview:
	@python3 scripts/init.py --dry-run

init-compact:
	@python3 scripts/init.py --compact

# Dependency-safe variant used by up/rebuild/update: creates .env when
# missing, never touches an existing one. Explicit `make init` is what
# merges .env.example updates into an existing file.
ensure-env:
	@python3 scripts/init.py --ensure

build:
	$(COMPOSE) build

up: ensure-env
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

test: test-unit
	@BRIDGE_PORT=$$(python3 scripts/init.py --get PORT_BRIDGE 2>/dev/null || true); \
	MCP_PORT=$$(python3 scripts/init.py --get PORT_MCP 2>/dev/null || true); \
	BRIDGE_PORT=$${BRIDGE_PORT:-8000}; \
	MCP_PORT=$${MCP_PORT:-9100}; \
	ready=0; \
	for attempt in 1 2 3 4 5 6 7 8 9 10; do \
		if curl -sf "http://localhost:$$BRIDGE_PORT/health" >/dev/null 2>&1 && curl -sf "http://localhost:$$MCP_PORT/health" >/dev/null 2>&1; then ready=1; break; fi; \
		sleep 2; \
	done; \
	if [ $$ready -ne 1 ]; then echo "Services did not become ready"; exit 1; fi; \
	PASS=0; FAIL=0; \
	echo "=== Integration Tests ==="; \
	echo "  bridge at localhost:$$BRIDGE_PORT, mcp at localhost:$$MCP_PORT"; \
	echo ""; \
	echo "[1/4] Bridge health (localhost:$$BRIDGE_PORT) ..."; \
	if curl -sf "http://localhost:$$BRIDGE_PORT/health" | python3 -m json.tool; then \
		PASS=$$((PASS+1)); echo "  PASS"; \
	else \
		FAIL=$$((FAIL+1)); echo "  FAIL"; \
	fi; \
	echo ""; \
	echo "[2/4] Bridge search endpoint ..."; \
	if curl --max-time 120 -sf "http://localhost:$$BRIDGE_PORT/search?q=hello+world&max_results=1" | python3 -c 'import json,sys; data=json.load(sys.stdin); print(json.dumps(data,indent=2)); sys.exit(0 if data.get("results") else 1)'; then \
		PASS=$$((PASS+1)); echo "  PASS"; \
	else \
		FAIL=$$((FAIL+1)); echo "  FAIL"; \
	fi; \
	echo ""; \
	echo "[3/4] MCP health (localhost:$$MCP_PORT) ..."; \
	if curl -sf "http://localhost:$$MCP_PORT/health" | python3 -m json.tool; then \
		PASS=$$((PASS+1)); echo "  PASS"; \
	else \
		FAIL=$$((FAIL+1)); echo "  FAIL (check MCP server code)"; \
	fi; \
	echo ""; \
	echo "[4/4] MCP tools list ..."; \
	MCP_SID=$$(curl -sf -D- -X POST "http://localhost:$$MCP_PORT/mcp" \
		-H "Content-Type: application/json" \
		-d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-06","capabilities":{},"clientInfo":{"name":"test","version":"0.1"}}}' 2>/dev/null \
		| grep -i '^mcp-session-id' | head -1 | tr -d '\r' | awk '{print $$2}'); \
	if [ -n "$$MCP_SID" ]; then \
		curl -sf -X POST "http://localhost:$$MCP_PORT/mcp" \
			-H "Content-Type: application/json" \
			-H "Mcp-Session-Id: $$MCP_SID" \
			-d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
			| python3 -m json.tool && PASS=$$((PASS+1)) && echo "  PASS" || { FAIL=$$((FAIL+1)); echo "  FAIL"; }; \
	else \
		FAIL=$$((FAIL+1)); echo "  FAIL (could not initialize MCP session)"; \
	fi; \
	echo ""; \
	echo "=== Results: $$PASS passed, $$FAIL failed ==="; \
	[ $$FAIL -eq 0 ]


# Unit tests run inside the containers when the stack is up, otherwise in a
# host venv (matching CI). Note: container runs test the *deployed image*, so
# after local edits either `make rebuild` first or let the host-venv fallback
# test the working tree directly.
test-unit:
	@echo "=== Unit Tests (bridge + mcp) ==="
	@if $(PS_NAMES) 2>/dev/null | grep -q '^ws-bridge$$'; then \
		echo "  (running inside containers — tests the deployed images)"; \
		$(EXEC_SVC) bridge python -m pytest -q bridge/tests || { echo "  FAILED: bridge unit tests"; exit 1; }; \
		$(EXEC_SVC) mcp python -m pytest -q tests || { echo "  FAILED: mcp unit tests"; exit 1; }; \
	else \
		echo "  (stack not running — using host venv, tests the working tree like CI)"; \
		$(MAKE) --no-print-directory test-unit-host; \
	fi
	@echo "  All unit tests passed"

test-unit-host:
	@test -d .venv || python3 -m venv .venv
	@.venv/bin/pip install --quiet -e "bridge/.[dev]" -r mcp/requirements.txt pytest
	@.venv/bin/python -m pytest bridge/tests mcp/tests tests -q

test-scrape:
	@BRIDGE_PORT=$$(python3 scripts/init.py --get PORT_BRIDGE 2>/dev/null || true); \
	BRIDGE_PORT=$${BRIDGE_PORT:-8000}; \
	ENGINE=$$(curl -sf "http://localhost:$$BRIDGE_PORT/health" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("engine", "unknown"))' 2>/dev/null || echo unknown); \
	CB=$$(date +%s); \
	echo "=== Scrape smoke test (example.com via $$ENGINE engine, cache-busted) ==="; \
	curl -sf -X POST "http://localhost:$$BRIDGE_PORT/scrape" \
		-H 'Content-Type: application/json' \
		-d "{\"url\": \"https://example.com/?cb=$$CB\", \"mode\": \"extract\"}" \
		| python3 -m json.tool || { echo "  FAILED (check 'make logs' and the engine container ws-$$ENGINE)"; exit 1; }

doctor:
	@./scripts/doctor.sh

# Exported so a query containing quotes/shell metacharacters never round-trips
# through a recipe command line.
export QUERY

test-search:
	@python3 scripts/search_diagnostic.py


rebuild: ensure-env down
	rm -rf bridge/__pycache__ mcp/__pycache__ scripts/__pycache__
	$(MAKE) build up

update: ensure-env down
	$(COMPOSE) pull
	$(PULL_IMAGE) docker.io/library/python:3.12.16-slim
	$(MAKE) build up

clean: down
	$(COMPOSE) down -v
	$(PRUNE)
	rm -rf .venv
