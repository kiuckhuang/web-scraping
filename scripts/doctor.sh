#!/usr/bin/env bash
# make doctor — diagnose common setup problems in the web-scrape stack.
# Exits non-zero if any check fails.
set -u

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

PASS=0
FAIL=0

ok() { printf '  OK    %s\n' "$1"; PASS=$((PASS + 1)); }
bad() { printf '  FAIL  %s\n' "$1"; FAIL=$((FAIL + 1)); }

# Read a value from .env, stripping inline comments (same dotenv-style rule
# as scripts/init.py, so "PORT=8000 # comment" cannot corrupt the value).
env_value() {
    sed -n "s/^$1=//p" .env 2>/dev/null | head -1 | sed 's/[[:space:]]#.*$//'
}

echo "=== Environment ==="

CONTAINER_CMD=""
CONTAINER_BIN=""
if [ "$(uname -s)" = "Darwin" ] && { command -v container >/dev/null 2>&1 || [ -x "$HOME/github/container/bin/container" ]; }; then
    CONTAINER_CMD="container"
    CONTAINER_BIN="$(command -v container || echo "$HOME/github/container/bin/container")"
    ok "apple container installed ($("$CONTAINER_BIN" --version 2>/dev/null | head -1))"
elif command -v podman >/dev/null 2>&1; then
    CONTAINER_CMD="podman"
    ok "podman installed ($(podman --version))"
elif command -v docker >/dev/null 2>&1; then
    CONTAINER_CMD="docker"
    ok "docker installed ($(docker --version))"
else
    bad "container runtime (podman, apple container or docker) not found in PATH"
fi

if [ -f .env ]; then
    ok ".env exists"
else
    bad ".env missing — run 'make init' first"
fi

if [ -f .env ]; then
    MCP_KEY=$(env_value MCP_API_KEY)
    case "$MCP_KEY" in
        ""|*change-me*)
            bad ".env MCP_API_KEY is empty or still the placeholder — run 'make init' to generate one"
            ;;
        *)
            ok "MCP_API_KEY looks set"
            ;;
    esac
else
    bad "cannot check MCP_API_KEY — .env is missing"
fi

echo ""
echo "=== Containers ==="
SEARXNG_ENABLED=$(env_value SEARXNG_ENABLED)
# Stock macOS ships bash 3.2, which has no ${var,,} lowercasing.
SEARXNG_ENABLED_LC=$(printf '%s' "${SEARXNG_ENABLED:-}" | tr '[:upper:]' '[:lower:]')
case "$SEARXNG_ENABLED_LC" in
    true|1|yes|on) SEARXNG_ENABLED=true ;;
    *) SEARXNG_ENABLED=false ;;
esac

if [ -n "$CONTAINER_CMD" ]; then
    SERVICES="egress-guard camoufox bridge mcp"
    if [ "$SEARXNG_ENABLED" = true ]; then SERVICES="$SERVICES valkey searxng"; fi
    for svc in $SERVICES; do
        if [ "$CONTAINER_CMD" = "container" ]; then
            RUNNING=$("$CONTAINER_BIN" ls 2>/dev/null | grep -q "ws-$svc" && echo yes || echo no)
        else
            RUNNING=$($CONTAINER_CMD ps --format '{{.Names}}' 2>/dev/null | grep -q "ws-$svc" && echo yes || echo no)
        fi
        if [ "$RUNNING" = "yes" ]; then
            ok "ws-$svc running"
        else
            bad "ws-$svc not running (start with 'make up')"
        fi
    done
else
    bad "cannot inspect containers without podman, apple container or docker"
fi

echo ""
echo "=== Health ==="

BRIDGE_PORT=$(env_value PORT_BRIDGE); BRIDGE_PORT=${BRIDGE_PORT:-8000}
MCP_PORT=$(env_value PORT_MCP); MCP_PORT=${MCP_PORT:-9100}
SEARXNG_PORT=$(env_value PORT_SEARXNG); SEARXNG_PORT=${SEARXNG_PORT:-8888}

BRIDGE_HEALTH=$(curl -sf "http://localhost:${BRIDGE_PORT}/health" 2>/dev/null)
if [ -n "$BRIDGE_HEALTH" ]; then
    ok "bridge /health"
    # Camoufox is NOT host-published by default (the raw Playwright websocket
    # endpoint has no auth/Origin checks), so its liveness is verified through
    # the bridge's internal probe — reported as services.browser in /health.
    # This also avoids the GNU-only `timeout` binary for a TCP probe.
    BROWSER_STATUS=$(printf '%s' "$BRIDGE_HEALTH" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("services", {}).get("browser", "unknown"))' 2>/dev/null || echo unknown)
    if [ "$BROWSER_STATUS" = "up" ]; then
        ok "camoufox browser (bridge internal probe)"
    else
        bad "camoufox browser down/unreachable (check 'make logs camoufox')"
    fi
else
    bad "bridge /health unreachable (check 'make logs bridge')"
fi

if curl -sf "http://localhost:${MCP_PORT}/health" >/dev/null 2>&1; then
    ok "mcp /health"
else
    bad "mcp /health unreachable (check 'make logs mcp')"
fi

if [ "$SEARXNG_ENABLED" = false ]; then
    ok "searxng disabled (SEARXNG_ENABLED=false)"
elif curl -sf "http://localhost:${SEARXNG_PORT}/healthz" >/dev/null 2>&1; then
    ok "searxng /healthz"
else
    bad "searxng /healthz unreachable (check 'make logs searxng')"
fi

echo ""
echo "=== Result: $PASS passed, $FAIL failed ==="
echo "Search engine availability is separate from health: run 'make test-search'."
[ "$FAIL" -eq 0 ]
