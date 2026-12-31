"""Network-free tests for the Apple container compose adapter."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec: dataclasses resolve string annotations through
    # sys.modules[cls.__module__] on Python 3.12 (CI).
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def adapter():
    return load("apple_compose", "scripts/apple_compose.py")


def svc(adapter, name: str, **kwargs):
    defaults = dict(name=name, container_name=f"ws-{name}")
    defaults.update(kwargs)
    return adapter.Service(**defaults)


# ---------------------------------------------------------------------------
# interpolate


def test_interpolate_compose_semantics(adapter):
    values = {"SET": "v", "EMPTY": ""}
    assert adapter.interpolate("${SET}", values) == "v"
    assert adapter.interpolate("${MISSING}", values) == ""
    assert adapter.interpolate("${MISSING:-d}", values) == "d"
    assert adapter.interpolate("${EMPTY:-d}", values) == "d"
    assert adapter.interpolate("${EMPTY-d}", values) == ""
    assert adapter.interpolate("${MISSING-d}", values) == "d"
    assert adapter.interpolate("$${SET}", values) == "${SET}"
    assert adapter.interpolate("a${SET}b", values) == "avb"


# ---------------------------------------------------------------------------
# qualify_url: intra-stack hostnames -> live addresses


def test_qualify_url_resolves_bare_service_hosts(adapter):
    values = {
        "_service_names": {"bridge", "camoufox"},
        "_addresses": {"bridge": "bridge.test", "camoufox": "192.168.64.6"},
    }
    assert adapter.qualify_url("http://bridge:8000", values) == "http://bridge.test:8000"
    assert adapter.qualify_url("ws://camoufox:9222/browser", values) == "ws://192.168.64.6:9222/browser"
    assert adapter.qualify_url("http://user:pass@bridge/x", values) == "http://user:pass@bridge.test/x"


def test_qualify_url_resolves_bare_service_name_values(adapter):
    values = {"_service_names": {"valkey"}, "_addresses": {"valkey": "192.168.64.4"}}
    assert adapter.qualify_url("valkey", values) == "192.168.64.4"
    assert adapter.qualify_url("browser", values) == "browser"


def test_qualify_url_leaves_other_values_alone(adapter):
    values = {"_service_names": {"bridge"}, "_addresses": {"bridge": "bridge.test"}}
    assert adapter.qualify_url("http://localhost:8000", values) == "http://localhost:8000"
    assert adapter.qualify_url("http://egress-guard.test:8081", values) == "http://egress-guard.test:8081"
    assert adapter.qualify_url("http://unknown:1", values) == "http://unknown:1"
    assert adapter.qualify_url("UTC", values) == "UTC"
    assert adapter.qualify_url("INFO", values) == "INFO"


def test_qualify_url_without_addresses_is_noop(adapter):
    values = {"_service_names": {"bridge"}, "_addresses": {}}
    assert adapter.qualify_url("http://bridge:8000", values) == "http://bridge:8000"


def test_service_env_qualifies_against_live_addresses(adapter):
    service = svc(adapter, "bridge", environment={"SEARXNG_URL": "http://searxng:8080", "TZ": "UTC"})
    values = {"_service_names": {"searxng", "bridge"}, "_addresses": {"searxng": "searxng.test"}}
    assert adapter.service_env(service, values) == {"SEARXNG_URL": "http://searxng.test:8080", "TZ": "UTC"}


# ---------------------------------------------------------------------------
# compose file translation


@pytest.fixture()
def parsed(adapter, monkeypatch):
    monkeypatch.setattr(adapter, "env_values", lambda: {"APP_UID": "501", "APP_GID": "20"})
    services, volumes = adapter.parse_compose(domain="test")
    names = set(services)
    values = {"_service_names": names, "_addresses": adapter._static_addresses(names, "test")}
    return adapter, services, volumes, values


def test_parse_compose_env_stays_raw_until_service_env(parsed):
    """parse_compose interpolates but leaves addressing to service_env()."""
    adapter, services, _, values = parsed
    assert services["bridge"].environment["SEARXNG_URL"] == "http://searxng:8080"
    assert services["camoufox"].environment["CAMOUFOX_PROXY_SERVER"] == "http://egress-guard:8081"
    resolved = {name: adapter.service_env(svc, values) for name, svc in services.items()}
    assert resolved["bridge"]["SEARXNG_URL"] == "http://searxng.test:8080"
    assert resolved["bridge"]["CAMOUFOX_WS_URL"] == "ws://camoufox.test:9222/browser"
    assert resolved["bridge"]["HTTP_FASTPATH_PROXY"] == "http://egress-guard.test:8082"
    assert resolved["camoufox"]["CAMOUFOX_PROXY_SERVER"] == "http://egress-guard.test:8081"
    assert resolved["mcp"]["BRIDGE_URL"] == "http://bridge.test:8000"
    assert resolved["searxng"]["VALKEY_HOST"] == "valkey.test"


def test_parse_compose_dns_and_ip_modes(adapter):
    """DNS mode qualifies names; IP fallback mode injects started containers' IPs."""
    services, _ = adapter.parse_compose(domain="test")
    names = set(services)
    dns_values = {"_service_names": names, "_addresses": adapter._static_addresses(names, "test")}
    ip_values = {"_service_names": names, "_addresses": {"camoufox": "192.168.64.6"}}
    bridge_dns = adapter.service_env(services["bridge"], dns_values)
    assert bridge_dns["CAMOUFOX_WS_URL"] == "ws://camoufox.test:9222/browser"
    bridge_ip = adapter.service_env(services["bridge"], ip_values)
    assert bridge_ip["CAMOUFOX_WS_URL"] == "ws://192.168.64.6:9222/browser"


def test_parse_compose_interpolates_ports_sizes_and_pins(parsed):
    adapter, services, volumes, _ = parsed
    assert services["bridge"].ports == ["127.0.0.1:8000:8000"]
    assert services["camoufox"].mem_limit == "4g"
    assert services["camoufox"].shm_size == "4gb"
    assert services["searxng"].image.startswith("docker.io/searxng/searxng:")
    assert set(volumes) == {"valkey-data", "searxng-data"}


def test_parse_compose_preserves_capabilities(parsed):
    _, services, _, _ = parsed
    assert services["camoufox"].cap_drop == ["ALL"]
    assert services["camoufox"].cap_add == ["SYS_CHROOT"]
    assert services["bridge"].cap_drop == ["ALL"]
    assert services["bridge"].cap_add == []


def test_parse_compose_dependency_graph(parsed):
    _, services, _, _ = parsed
    assert services["bridge"].depends_on == ["camoufox"]
    assert services["mcp"].depends_on == ["bridge"]
    assert services["camoufox"].depends_on == ["egress-guard"]
    assert services["searxng"].depends_on == ["valkey"]


# ---------------------------------------------------------------------------
# ordering and profiles


def test_order_services_topological(adapter):
    a = svc(adapter, "a")
    b = svc(adapter, "b", depends_on=["a"])
    c = svc(adapter, "c", depends_on=["b", "a"])
    assert [s.name for s in adapter.order_services([c, b, a])] == ["a", "b", "c"]


def test_order_services_rejects_unknown_and_cycles(adapter):
    with pytest.raises(SystemExit, match="depends on disabled"):
        adapter.order_services([svc(adapter, "a", depends_on=["ghost"])])
    x = svc(adapter, "x", depends_on=["y"])
    y = svc(adapter, "y", depends_on=["x"])
    with pytest.raises(SystemExit, match="cyclic"):
        adapter.order_services([x, y])


def test_enabled_services_honors_searxng_profile(adapter, monkeypatch):
    monkeypatch.setattr(adapter, "env_values", lambda: {})
    services, _ = adapter.parse_compose()
    values_off = {"SEARXNG_ENABLED": "false"}
    values_on = {"SEARXNG_ENABLED": "true"}

    off = [s.name for s in adapter.enabled_services(services, values_off)]
    on = [s.name for s in adapter.enabled_services(services, values_on)]
    assert "searxng" not in off and "valkey" not in off
    assert "searxng" in on and "valkey" in on
    assert off == ["egress-guard", "camoufox", "bridge", "mcp"]
    assert on == ["egress-guard", "valkey", "searxng", "camoufox", "bridge", "mcp"]


# ---------------------------------------------------------------------------
# run argv construction


def test_run_argv_camoufox(adapter):
    camoufox = svc(
        adapter, "camoufox",
        image="localhost/ws-camoufox:local",
        mem_limit="4g", shm_size="4gb",
        cap_drop=["ALL"], cap_add=["SYS_CHROOT"],
        environment={"TZ": "UTC", "CAMOUFOX_PORT": "9222"},
        ports=["127.0.0.1:9223:9222"],
    )
    argv = adapter.run_argv("/bin/container", camoufox, {"TZ": "UTC"})
    assert argv[:4] == ["/bin/container", "run", "-d", "--name"]
    assert "ws-camoufox" in argv
    assert argv[argv.index("--network") + 1] == "default,alias=camoufox"
    assert argv[argv.index("--memory") + 1] == "4G"
    assert argv[argv.index("--shm-size") + 1] == "4G"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert argv[argv.index("--cap-add") + 1] == "SYS_CHROOT"
    assert argv[argv.index("-p") + 1] == "127.0.0.1:9223:9222"
    assert argv[argv.index("-e") + 1] == "TZ=UTC"
    assert argv[-1] == "localhost/ws-camoufox:local"


def test_run_argv_entrypoint_and_command(adapter):
    searxng = svc(
        adapter, "searxng", image="docker.io/searxng/searxng:latest",
        entrypoint=["/bin/sh", "/usr/local/bin/ws-searxng-entrypoint.sh"],
        command=["valkey-server", "--save", "30 1"],
    )
    argv = adapter.run_argv("/bin/container", searxng, {})
    assert argv[argv.index("--entrypoint") + 1] == "/bin/sh"
    assert argv[argv.index("docker.io/searxng/searxng:latest") + 1:] == [
        "/usr/local/bin/ws-searxng-entrypoint.sh", "valkey-server", "--save", "30 1",
    ]


def test_as_args_splits_string_commands_like_compose(adapter):
    assert adapter._as_args("valkey-server --save 30 1 --loglevel warning") == [
        "valkey-server", "--save", "30", "1", "--loglevel", "warning",
    ]
    assert adapter._as_args(["a", "b"]) == ["a", "b"]
    assert adapter._as_args(None) == []


# ---------------------------------------------------------------------------
# volume specs, sizes, healthchecks, DNS list parsing


def test_volume_spec_resolution(adapter):
    assert adapter.volume_spec("valkey-data:/data") == "valkey-data:/data"
    assert adapter.volume_spec("valkey-data:/data:ro") == "valkey-data:/data:ro"
    bind = adapter.volume_spec("./searxng/limiter.toml:/etc/searxng/limiter.toml:ro")
    assert bind == f"{ROOT}/searxng/limiter.toml:/etc/searxng/limiter.toml:ro"
    assert adapter.volume_spec("/abs/path:/target").startswith("/abs/path:/target")


def test_normalize_size(adapter):
    assert adapter.normalize_size("256m") == "256M"
    assert adapter.normalize_size("1g") == "1G"
    assert adapter.normalize_size("4gb") == "4G"
    assert adapter.normalize_size("512") == "512B"
    assert adapter.normalize_size("weird") == "weird"


def test_health_argv_cmd_and_shell(adapter):
    guard = svc(adapter, "egress-guard", healthcheck={"test": ["CMD", "valkey-cli", "ping"]})
    assert adapter.health_argv(guard) == ["valkey-cli", "ping"]
    bridge = svc(adapter, "bridge", healthcheck={"test": ["CMD-SHELL", "curl -sf http://localhost/health"]})
    assert adapter.health_argv(bridge) == ["sh", "-c", "curl -sf http://localhost/health"]
    bare = svc(adapter, "x", healthcheck={"test": "python -c 'ok()'"})
    assert adapter.health_argv(bare) == ["sh", "-c", "python -c 'ok()'"]


def test_health_deadline_uses_compose_fields(adapter):
    fast = svc(adapter, "fast", healthcheck={"interval": "5s", "retries": 2, "timeout": "1s"})
    slow = svc(adapter, "slow", healthcheck={
        "interval": "60s", "retries": 5, "timeout": "5s", "start_period": "20s",
    })
    assert 10 < adapter.health_deadline(fast) < 30
    assert adapter.health_deadline(slow) >= 300


@pytest.mark.parametrize("recovers", [True, False])
def test_stalled_health_probe_respects_both_timeouts(adapter, monkeypatch, recovers):
    service = svc(adapter, "bridge", healthcheck={"test": ["CMD", "check"], "timeout": "1500ms"})
    now = 0.0
    attempts = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def probe(args, *, timeout, **kwargs):
        attempts.append(timeout)
        if recovers and len(attempts) == 2:
            return subprocess.CompletedProcess(args, 0)
        advance(timeout)
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(adapter, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(adapter, "health_deadline", lambda service: 4.0)
    monkeypatch.setattr(adapter.subprocess, "run", probe)
    assert adapter.wait_healthy("container", service) is recovers
    assert attempts == [1.5, 0.5]
    assert now <= 4.0


def test_parse_dns_domains_table(adapter):
    assert adapter._parse_dns_domains("DOMAIN\n") == set()
    assert adapter._parse_dns_domains("DOMAIN\ntest\n") == {"test"}
    assert adapter._parse_dns_domains("DOMAIN\ntest  \nws.local\n") == {"test", "ws.local"}


# ---------------------------------------------------------------------------
# named-volume normalization


def test_volume_init_makes_lost_found_traversable(adapter):
    """Apple ext4 volumes carry lost+found; entrypoints abort on it once chowned."""
    argv = adapter.volume_init_argv("/bin/container", "valkey-data", "docker.io/valkey/valkey:9.2.2-alpine")
    assert argv[:3] == ["/bin/container", "run", "--rm"]
    assert argv[argv.index("--entrypoint") + 1] == "/bin/sh"  # never the image's own entrypoint
    assert "FOWNER" in argv and "DAC_OVERRIDE" in argv
    assert "valkey-data:/vol" in argv
    assert argv[-2:] == ["-c", "chmod 755 /vol/lost+found 2>/dev/null || true"]


def test_referenced_volumes_maps_name_to_service_image(parsed):
    adapter, services, _, _ = parsed
    volumes = adapter.referenced_volumes(list(services.values()))
    assert volumes["valkey-data"] == services["valkey"].image
    assert volumes["searxng-data"] == services["searxng"].image


# ---------------------------------------------------------------------------
#  Review batch: nested interpolation, healthcheck, env-file, fingerprints
# ---------------------------------------------------------------------------

def test_interpolate_nested_defaults_inner_first(adapter):
    values = {"EGRESS_GUARD_HOST": "egress-guard.test"}
    nested = "${JINA_PROXY:-http://${EGRESS_GUARD_HOST:-egress-guard}:8082}"
    assert adapter.interpolate(nested, values) == "http://egress-guard.test:8082"
    assert adapter.interpolate(nested, {**values, "JINA_PROXY": "http://proxy:3128"}) == "http://proxy:3128"
    assert adapter.interpolate("${A:-${B:-c}}", {"A": "x"}) == "x"
    assert adapter.interpolate("${A:-${B:-c}}", {"B": "y"}) == "y"
    assert adapter.interpolate("${A:-${B:-c}}", {}) == "c"


def test_parse_compose_leaves_no_unresolved_placeholders(parsed):
    _, services, _, _ = parsed
    env = services["bridge"].environment
    for key in ("JINA_PROXY", "EXA_PROXY", "CERAMIC_PROXY", "TINYFISH_PROXY", "HTTP_FASTPATH_PROXY"):
        assert "${" not in env[key], (key, env[key])


def test_parse_compose_interpolates_healthcheck_fields(parsed):
    _, services, _, _ = parsed
    for service in services.values():
        assert "${" not in str(service.healthcheck or {})


def test_stack_fingerprint_tracks_env_changes(adapter, monkeypatch):
    services, _ = adapter.parse_compose(domain="test")
    values = {"_service_names": set(services), "_addresses": {}}
    before = adapter.stack_fingerprint([services["mcp"]], values)
    monkeypatch.setenv("MCP_API_KEY", "rotated-key-for-fingerprint-test")
    services_after, _ = adapter.parse_compose(domain="test")
    after = adapter.stack_fingerprint([services_after["mcp"]], values)
    assert before != after


@pytest.fixture()
def deployment(adapter, monkeypatch, tmp_path):
    service = svc(adapter, "bridge", image="bridge:test", mem_limit="1g")
    services = {"bridge": service}
    calls = []
    monkeypatch.setattr(adapter, "ROOT", tmp_path)
    monkeypatch.setattr(adapter, "STATE_FILE", tmp_path / "state")
    monkeypatch.setattr(adapter, "find_binary", lambda: "container")
    monkeypatch.setattr(adapter, "ensure_dns_domain", lambda binary: "test")
    monkeypatch.setattr(adapter, "registered_dns_domains", lambda binary: {"test"})
    monkeypatch.setattr(adapter, "parse_compose", lambda: (services, ["test-data"]))
    monkeypatch.setattr(adapter, "env_values", lambda: {})
    monkeypatch.setattr(adapter, "container_state", lambda binary: {"ws-bridge": ("running", "192.0.2.1")})
    monkeypatch.setattr(adapter, "_warn_if_publishing_blocked", lambda *args: None)

    def run(argv, **kwargs):
        calls.append(argv[1:])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(adapter.subprocess, "run", run)
    return services, calls


@pytest.mark.parametrize("change", [None, "missing", "memory", "shm", "capability", "ip"])
def test_up_reuses_only_matching_dns_containers(adapter, monkeypatch, deployment, change):
    services, calls = deployment
    service = services["bridge"]
    if change != "missing":
        adapter._write_state(adapter.stack_fingerprint([service], {}))
    if change == "ip":
        monkeypatch.setattr(adapter, "registered_dns_domains", lambda binary: set())
    elif change == "memory":
        service.mem_limit = "2g"
    elif change == "shm":
        service.shm_size = "512m"
    elif change == "capability":
        service.cap_drop = ["ALL"]

    assert adapter.cmd_up(SimpleNamespace(force=False)) == 0
    lifecycle = [args[0] for args in calls if args[0] in ("delete", "run", "start")]
    assert lifecycle == ([] if change is None else ["delete", "run"])
    assert adapter._read_state() == adapter.stack_fingerprint([service], {})


def test_image_failure_preserves_running_stack_and_state(adapter, monkeypatch, deployment):
    services, calls = deployment
    services["mcp"] = svc(adapter, "mcp", image="missing", depends_on=["bridge"])
    adapter._write_state("previous")

    def unavailable(binary, service, values):
        if service.name == "mcp":
            raise SystemExit("pull failed")

    monkeypatch.setattr(adapter, "ensure_image", unavailable)
    with pytest.raises(SystemExit, match="pull failed"):
        adapter.cmd_up(SimpleNamespace(force=False))
    assert not any(args[0] in ("stop", "delete", "run") for args in calls)
    assert adapter._read_state() == "previous"


def test_rollback_after_failed_replacement_recreates_containers(adapter, monkeypatch, deployment):
    services, calls = deployment
    service = services["bridge"]
    original = adapter.stack_fingerprint([service], {})
    adapter._write_state(original)
    service.mem_limit = "2g"
    monkeypatch.setattr(adapter, "wait_healthy", lambda binary, service: service.mem_limit == "1g")
    assert adapter.cmd_up(SimpleNamespace(force=False)) == 1
    assert adapter._read_state() is None
    service.mem_limit = "1g"
    calls.clear()
    assert adapter.cmd_up(SimpleNamespace(force=False)) == 0
    assert [a[0] for a in calls if a[0] in ("delete", "run")] == ["delete", "run"]
    assert adapter._read_state() == original


def test_running_volume_is_not_mounted_by_helper(adapter, deployment):
    services, calls = deployment
    service = services["bridge"]
    service.volumes = ["test-data:/data"]
    adapter._write_state(adapter.stack_fingerprint([service], {}))
    assert adapter.cmd_up(SimpleNamespace(force=False)) == 0
    assert not any(args[0] == "run" for args in calls)


def test_missing_ip_stops_before_dependent_start(adapter, monkeypatch, deployment):
    services, calls = deployment
    services["mcp"] = svc(adapter, "mcp", image="mcp:test", depends_on=["bridge"])
    monkeypatch.setattr(adapter, "registered_dns_domains", lambda binary: set())
    monkeypatch.setattr(adapter, "container_state", lambda binary: {})
    with pytest.raises(SystemExit, match="No IPv4 address.*ws-bridge"):
        adapter.cmd_up(SimpleNamespace(force=False))
    assert [a[a.index("--name") + 1] for a in calls if a[0] == "run"] == ["ws-bridge"]
    assert adapter._read_state() is None


def test_failed_teardown_keeps_volumes(adapter, monkeypatch, deployment):
    _, calls = deployment

    def run(argv, **kwargs):
        calls.append(argv[1:])
        return subprocess.CompletedProcess(argv, int(argv[1] == "delete"))

    monkeypatch.setattr(adapter.subprocess, "run", run)
    assert adapter.cmd_down(SimpleNamespace(volumes=True)) == 1
    assert ["delete", "--force", "ws-bridge"] in calls
    assert not any(a[0] == "volume" for a in calls)


def test_write_private_env_file_is_private(adapter):
    path = adapter.write_private_env_file({"A": "1", "B": "two"})
    try:
        assert Path(path).stat().st_mode & 0o777 == 0o600
        assert Path(path).read_text() == "A=1\nB=two\n"
    finally:
        Path(path).unlink()


def test_run_argv_uses_env_file_for_secrets(adapter):
    service = svc(adapter, "bridge", image="img")
    argv = adapter.run_argv("/bin/container", service, {"A": "1"}, env_file="/tmp/ws-env")
    assert "--env-file" in argv
    assert argv[argv.index("--env-file") + 1] == "/tmp/ws-env"
    assert "-e" not in argv


def test_parse_published_port_handles_all_compose_shapes(adapter):
    assert adapter._parse_published_port("8000:8000") == ("127.0.0.1", "8000")
    assert adapter._parse_published_port("127.0.0.1:8000:8000") == ("127.0.0.1", "8000")
    assert adapter._parse_published_port("0.0.0.0:9100:9100/tcp") == ("127.0.0.1", "9100")
    assert adapter._parse_published_port("[::1]:9100:9100") == ("::1", "9100")
    assert adapter._parse_published_port("[::]:9100:9100/tcp") == ("::1", "9100")
    assert adapter._parse_published_port("8000") is None
    assert adapter._parse_published_port("") is None


# ---------------------------------------------------------------------------
# ensure_dns_domain: non-invasive config mutation


@pytest.fixture()
def dns_config(adapter, monkeypatch, tmp_path):
    """Point CONTAINER_CONFIG at a temp file; fake the container CLI calls."""
    config = tmp_path / "config.toml"
    monkeypatch.setattr(adapter, "CONTAINER_CONFIG", config)
    calls = []
    monkeypatch.setattr(adapter, "run", lambda binary, *args, **kwargs: calls.append(list(args)) or
                        __import__("subprocess").CompletedProcess(args=[], returncode=0))
    states = {"running": 0}
    monkeypatch.setattr(adapter, "container_state",
                        lambda binary: {f"c{i}": ("Running", "") for i in range(states["running"])})
    monkeypatch.delenv("APPLE_CONTAINER_SKIP_DNS_SETUP", raising=False)
    monkeypatch.delenv("APPLE_CONTAINER_DNS_DOMAIN", raising=False)
    return config, calls, states


def test_ensure_dns_domain_writes_config_and_restarts_when_running(adapter, dns_config):
    config, calls, states = dns_config
    states["running"] = 2
    domain = adapter.ensure_dns_domain("/bin/container")
    assert domain == adapter.DNS_DOMAIN_DEFAULT
    assert "domain" in config.read_text()
    assert ["system", "stop"] in calls and ["system", "start"] in calls


def test_ensure_dns_domain_skips_restart_when_idle(adapter, dns_config):
    config, calls, states = dns_config
    states["running"] = 0
    adapter.ensure_dns_domain("/bin/container")
    assert "domain" in config.read_text()
    assert calls == []  # an idle system must not be stopped/started


def test_ensure_dns_domain_backup_is_timestamped_and_preserves_content(adapter, dns_config, monkeypatch):
    config, _calls, _states = dns_config
    config.write_text("[dns]\n# user comment\n")
    monkeypatch.setattr(adapter.time, "strftime", lambda fmt: "20990101000000")
    adapter.ensure_dns_domain("/bin/container")
    # The backup carries a timestamp (repeated runs cannot overwrite it) and
    # preserves the user's original content.
    backup = config.parent / "config.toml.bak-20990101000000"
    assert backup.exists()
    assert "user comment" in backup.read_text()


def test_ensure_dns_domain_honors_domain_env(adapter, dns_config, monkeypatch):
    config, _calls, _states = dns_config
    monkeypatch.setenv("APPLE_CONTAINER_DNS_DOMAIN", "mystack")
    domain = adapter.ensure_dns_domain("/bin/container")
    assert domain == "mystack"
    assert "mystack" in config.read_text()


def test_ensure_dns_domain_skip_env_fails_with_instructions(adapter, dns_config, monkeypatch):
    _config, _calls, _states = dns_config
    monkeypatch.setenv("APPLE_CONTAINER_SKIP_DNS_SETUP", "1")
    with pytest.raises(SystemExit) as exc:
        adapter.ensure_dns_domain("/bin/container")
    assert "APPLE_CONTAINER_SKIP_DNS_SETUP" in str(exc.value)


@pytest.mark.parametrize("skip", ["0", "1"])
def test_ensure_dns_domain_existing_domain_is_untouched(adapter, dns_config, monkeypatch, skip):
    config, calls, _states = dns_config
    monkeypatch.setenv("APPLE_CONTAINER_SKIP_DNS_SETUP", skip)
    config.write_text('[dns]\ndomain = "existing"\n')
    domain = adapter.ensure_dns_domain("/bin/container")
    assert domain == "existing"
    assert calls == []  # nothing written, nothing restarted


def test_dns_setup_preserves_commented_table(adapter, dns_config):
    config, _, _ = dns_config
    config.write_text("[dns] # local resolver\nport = 53\n")
    domain = adapter.ensure_dns_domain("container")
    assert tomllib.loads(config.read_text())["dns"] == {"port": 53, "domain": domain}
    assert "# local resolver" in config.read_text()


@pytest.mark.parametrize("original", ["[broken", 'dns = { port = 53 }', '[dns]\ndomain = ""', 'dns = 42'])
def test_dns_setup_stops_before_unsafe_edit(adapter, dns_config, original):
    config, calls, states = dns_config
    states["running"] = 1
    config.write_text(original)
    with pytest.raises(SystemExit, match="config.toml"):
        adapter.ensure_dns_domain("container")
    assert config.read_text() == original
    assert calls == []
