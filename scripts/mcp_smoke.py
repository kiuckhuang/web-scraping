"""Exercise the local MCP handshake and tool discovery without invoking tools."""
from __future__ import annotations

import json
import os
import sys
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from typing import Any

from init import ENV_FILE, parse_env_file


def check_tools(port: int, api_key: str) -> list[str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def request(method: str, params: dict[str, Any], request_id: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            payload["id"] = request_id
        # Direct loopback connection: no proxy or redirect handling for local credentials.
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
            conn.request("POST", "/mcp", json.dumps(payload), headers)
            response = conn.getresponse()
            if method == "initialize" and (sid := response.getheader("Mcp-Session-Id")):
                headers["Mcp-Session-Id"] = sid
            if response.status != (202 if request_id is None else 200):
                raise RuntimeError(f"{method}: HTTP {response.status}")
            if request_id is None:
                return {}
            data = json.load(response)
            if (not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or data.get("id") != request_id
                    or "error" in data or not isinstance(data.get("result"), dict)):
                raise RuntimeError(f"{method}: invalid JSON-RPC result or server error")
            return data["result"]

    try:
        result = request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                        "clientInfo": {"name": "stack-smoke", "version": "1"}}, 1)
        if "Mcp-Session-Id" not in headers or not isinstance(result.get("protocolVersion"), str):
            raise RuntimeError("initialize: missing session or protocol version")
        headers["MCP-Protocol-Version"] = result["protocolVersion"]
        request("notifications/initialized", {})
        tools = request("tools/list", {}, 2).get("tools")
        if not isinstance(tools, list) or not all(isinstance(t, dict) and isinstance(t.get("name"), str) for t in tools):
            raise RuntimeError("tools/list: malformed tools")
        names = [t["name"] for t in tools]
        missing = {"search_web", "scrape_url", "search_and_scrape"}.difference(names)
        if missing:
            raise RuntimeError(f"tools/list: missing {', '.join(sorted(missing))}")
        return names
    finally:
        if "Mcp-Session-Id" in headers:
            # Preserve the discovery error when cleanup also fails.
            failed = sys.exception() is not None
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
                    conn.request("DELETE", "/mcp", headers=headers)
                    if conn.getresponse().status not in (200, 204):
                        raise RuntimeError("MCP session cleanup failed")
            except (OSError, HTTPException, ValueError, RuntimeError):
                if not failed:
                    raise
                print("MCP session cleanup also failed", file=sys.stderr)


if __name__ == "__main__":
    config = parse_env_file(ENV_FILE) if ENV_FILE.exists() else {}
    try:
        tools = check_tools(int(sys.argv[1]), os.environ.get("MCP_API_KEY", config.get("MCP_API_KEY", "")).strip())
    except (OSError, HTTPException, ValueError, RuntimeError) as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        raise SystemExit(f"MCP smoke test failed: {detail}") from exc
    print(f"  {len(tools)} tools: {', '.join(tools)}")
