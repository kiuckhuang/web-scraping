"""Connection-time DNS checks and pinning, without network traffic."""
from __future__ import annotations

import email.message
import socket
import socketserver
import threading
from types import SimpleNamespace

import pytest

from bridge import egress_guard, ssrf


@pytest.mark.parametrize("address", ["100.64.0.1", "127.0.0.1", "169.254.169.254", "192.168.1.1",
                                    "::ffff:127.0.0.1", "2001:db8::1", "224.0.0.1"])
def test_non_global_connection_rejected(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 1, 6, "", (address, 443))])
    with pytest.raises(ssrf.UrlBlockedError):
        egress_guard.open_public_connection("target.example", 443)


def test_upstream_receives_validated_ip_not_hostname(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 1, 6, "", ("93.184.216.34", 443))])
    calls = []
    marker = object()

    def tunnel(*args):
        calls.append(args)
        return marker

    monkeypatch.setattr(egress_guard, "_upstream_tunnel", tunnel)
    assert egress_guard.open_public_connection("target.example", 443, "http://proxy:8080") is marker
    assert calls == [("93.184.216.34", 443, "http://proxy:8080")]


def test_cached_public_verdict_cannot_bypass_rebinding(monkeypatch):
    monkeypatch.setattr(ssrf, "_dns_cache", {"target.example": (0, "public")})
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(ssrf.UrlBlockedError):
        egress_guard.open_public_connection("target.example", 443)


class FakeSocket:
    def __init__(self, reply):
        self.reply = bytearray(reply)
        self.sent = []
        self.closed = False

    def recv(self, size):
        chunk = bytes(self.reply[:size])
        del self.reply[:size]
        return chunk

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


def test_http_upstream_connect_pins_ip_and_encodes_credentials(monkeypatch):
    sock = FakeSocket(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: sock)
    assert egress_guard._upstream_tunnel("93.184.216.34", 443, "http://user:pass@proxy:8080") is sock
    assert b"CONNECT 93.184.216.34:443 HTTP/1.1" in sock.sent[0]
    assert b"Proxy-Authorization: Basic dXNlcjpwYXNz" in sock.sent[0]


def test_socks_upstream_uses_ip_address_type(monkeypatch):
    sock = FakeSocket(b"\x05\x00\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: sock)
    egress_guard._upstream_tunnel("93.184.216.34", 443, "socks5://proxy:1080")
    assert sock.sent[1] == b"\x05\x01\x00\x01" + socket.inet_aton("93.184.216.34") + b"\x01\xbb"


def test_upstream_rejection_closes_connection(monkeypatch):
    sock = FakeSocket(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: sock)
    with pytest.raises(OSError):
        egress_guard._upstream_tunnel("93.184.216.34", 443, "http://proxy:8080")
    assert sock.closed


# ---------------------------------------------------------------------------
#  GuardHandler request forwarding (CONNECT + absolute-URI GET)
# ---------------------------------------------------------------------------


class _RecordingRemote:
    """Fake upstream socket: records sends; recv delivers scripted bytes."""

    def __init__(self, recv_script=None):
        self.sent = []
        self.recv_script = list(recv_script or [])
        self.shutdown_calls = []
        self.closed = False

    def settimeout(self, _t):
        pass

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, size):
        if self.recv_script:
            return self.recv_script.pop(0)
        raise OSError("script exhausted")

    def shutdown(self, how):
        self.shutdown_calls.append(how)

    def close(self):
        self.closed = True


def _make_handler(path, command="CONNECT", headers=None, upstream_proxy=""):
    """A GuardHandler without the BaseHTTPRequestHandler socket setup."""
    handler = object.__new__(egress_guard.GuardHandler)
    handler.path = path
    handler.command = command
    handler.headers = email.message.Message()
    for key, value in (headers or {}).items():
        handler.headers[key] = value
    handler.close_connection = False
    handler.connection = SimpleNamespace(name="client-conn")
    handler.server = SimpleNamespace(upstream_proxy=upstream_proxy)
    handler.client_address = ("127.0.0.1", 1234)
    handler.responses = []
    handler.errors = []
    handler.send_response = lambda code, msg="": handler.responses.append((code, msg))
    handler.end_headers = lambda: None
    handler.send_error = lambda code, msg="": handler.errors.append((code, msg))
    return handler


def test_connect_forwarding_establishes_tunnel(monkeypatch):
    remote = _RecordingRemote()
    relays = []
    monkeypatch.setattr(egress_guard, "open_public_connection", lambda h, p, proxy="": remote)
    monkeypatch.setattr(egress_guard, "_relay", lambda left, right: relays.append((left, right)))
    handler = _make_handler("target.example:443", command="CONNECT")
    handler._forward(tunnel=True)
    assert handler.responses == [(200, "Connection Established")]
    assert handler.errors == []
    assert relays == [(handler.connection, remote)]


def test_get_forwarding_rewrites_request_line(monkeypatch):
    remote = _RecordingRemote()
    monkeypatch.setattr(egress_guard, "open_public_connection", lambda h, p, proxy="": remote)
    monkeypatch.setattr(egress_guard, "_relay", lambda left, right: None)
    headers = {
        "Proxy-Authorization": "Basic secret",
        "Proxy-Connection": "keep-alive",
        "Connection": "keep-alive",
        "Host": "internal.name",
        "X-Custom": "kept",
    }
    handler = _make_handler("http://target.example/some/path?q=1", command="GET", headers=headers)
    handler._forward(tunnel=False)
    request_line = remote.sent[0].decode("iso-8859-1")
    lines = request_line.split("\r\n")
    assert lines[0] == "GET /some/path?q=1 HTTP/1.1"
    # Hop-by-hop headers are stripped; Host is rewritten to the destination
    # (port 80 omitted) and Connection forced to close.
    assert "Host: target.example" in lines
    assert "Connection: close" in lines
    assert not any(lower in line.lower() for line in lines for lower in ("proxy-authorization", "x-forwarded"))
    assert "X-Custom: kept" in lines


def test_get_forwarding_keeps_nonstandard_port_in_host(monkeypatch):
    remote = _RecordingRemote()
    monkeypatch.setattr(egress_guard, "open_public_connection", lambda h, p, proxy="": remote)
    monkeypatch.setattr(egress_guard, "_relay", lambda left, right: None)
    handler = _make_handler("http://target.example:8080/x", command="GET")
    handler._forward(tunnel=False)
    assert "Host: target.example:8080" in remote.sent[0].decode("iso-8859-1").split("\r\n")


def test_forward_rejects_credentials_in_proxy_destination(monkeypatch):
    called = []
    monkeypatch.setattr(egress_guard, "open_public_connection", lambda *a, **k: called.append(a))
    handler = _make_handler("http://user:pass@target.example/x", command="GET")
    handler._forward(tunnel=False)
    assert called == []
    assert handler.errors and handler.errors[0][0] == 502


def test_forward_maps_blocked_destination_to_403(monkeypatch):
    def blocked(host, port, proxy=""):
        raise ssrf.UrlBlockedError(403, "Access to non-global addresses is blocked")

    monkeypatch.setattr(egress_guard, "open_public_connection", blocked)
    handler = _make_handler("http://127.0.0.1:80/x", command="GET")
    handler._forward(tunnel=False)
    assert handler.errors == [(403, "Egress destination rejected or unavailable")]


def test_forward_maps_unreachable_destination_to_502(monkeypatch):
    def unreachable(host, port, proxy=""):
        raise OSError("connection refused")

    monkeypatch.setattr(egress_guard, "open_public_connection", unreachable)
    handler = _make_handler("http://target.example:80/x", command="GET")
    handler._forward(tunnel=False)
    assert handler.errors == [(502, "Egress destination rejected or unavailable")]


# ---------------------------------------------------------------------------
#  _relay — bidirectional forwarding, half-close, idle budget
# ---------------------------------------------------------------------------

class _ScriptedSelect:
    """Fake select(): returns scripted ready-lists; raises when exhausted."""

    def __init__(self, script):
        self.script = list(script)

    def select(self, rlist, wlist, xlist, timeout):
        if not self.script:
            raise _RelayDone()
        return self.script.pop(0), [], []


class _RelayDone(Exception):
    pass


def _relay_sockets(left_script, right_script):
    left = _RecordingRemote(left_script)
    right = _RecordingRemote(right_script)
    return left, right


def test_relay_forwards_both_directions(monkeypatch):
    left, right = _relay_sockets([b"request-bytes"], [b"response-bytes"])
    script = _ScriptedSelect([[left], [right]])
    monkeypatch.setattr(egress_guard, "select", script)
    try:
        egress_guard._relay(left, right)
    except _RelayDone:
        pass
    assert right.sent == [b"request-bytes"]
    assert left.sent == [b"response-bytes"]


def test_relay_half_close_drains_other_direction(monkeypatch):
    left, right = _relay_sockets([b""], [b"final-bytes"])  # left closes first
    script = _ScriptedSelect([[left], [right]])
    monkeypatch.setattr(egress_guard, "select", script)
    try:
        egress_guard._relay(left, right)
    except _RelayDone:
        pass
    # The closed direction was dropped and the peer got a write-half shutdown;
    # the remaining direction still drained.
    assert right.shutdown_calls == [socket.SHUT_WR]
    assert left.sent == [b"final-bytes"]


def test_relay_returns_when_idle_budget_exhausted(monkeypatch):
    left, right = _relay_sockets([], [])
    monkeypatch.setattr(egress_guard, "IDLE_TIMEOUT", -1.0)

    def never(*a, **k):
        raise AssertionError("select must not run once the budget is exhausted")

    monkeypatch.setattr(egress_guard, "select", never)
    egress_guard._relay(left, right)  # returns without relaying anything


# ---------------------------------------------------------------------------
#  GuardServer slot bounding
# ---------------------------------------------------------------------------

def test_guard_server_rejects_when_slots_exhausted():
    server = object.__new__(egress_guard.GuardServer)
    server._slots = threading.BoundedSemaphore(1)
    server._slots.acquire(blocking=False)  # the single slot is in use
    rejected = []
    server.shutdown_request = lambda request: rejected.append(request)
    server.process_request("req", ("127.0.0.1", 1))
    assert rejected == ["req"]


def test_guard_server_releases_slot_after_handler(monkeypatch):
    server = object.__new__(egress_guard.GuardServer)
    server._slots = threading.BoundedSemaphore(1)
    server._slots.acquire(blocking=False)
    ran = []
    monkeypatch.setattr(socketserver.ThreadingMixIn, "process_request_thread",
                        lambda self, request, client_address: ran.append(request))
    server.process_request_thread("req", ("127.0.0.1", 1))
    assert ran == ["req"]
    assert server._slots.acquire(blocking=False) is True  # slot released


def test_guard_server_releases_slot_even_when_handler_raises(monkeypatch):
    server = object.__new__(egress_guard.GuardServer)
    server._slots = threading.BoundedSemaphore(1)
    server._slots.acquire(blocking=False)

    def boom(self, request, client_address):
        raise RuntimeError("handler crashed")

    monkeypatch.setattr(socketserver.ThreadingMixIn, "process_request_thread", boom)
    with pytest.raises(RuntimeError):
        server.process_request_thread("req", ("127.0.0.1", 1))
    assert server._slots.acquire(blocking=False) is True  # finally released it
