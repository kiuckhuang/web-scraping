"""Initialization must never replace deployment choices or rotate keys."""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def init(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("env_init", ROOT / "scripts/init.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ENV_FILE", tmp_path / ".env")
    return module


def run(init, monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["init.py", *args])
    init.main()


def test_new_file_is_compact_private_and_idempotent(init, monkeypatch):
    run(init, monkeypatch)
    values = init.parse_env_file(init.ENV_FILE)
    assert set(values) == set(init.parse_env_file(init.TEMPLATE))
    assert len(values) <= 17
    assert "BRIDGE_CACHE_TTL" not in values
    assert "change-me" not in values["MCP_API_KEY"]
    assert init.ENV_FILE.stat().st_mode & 0o777 == 0o600
    before = init.ENV_FILE.read_bytes()
    run(init, monkeypatch)
    assert init.ENV_FILE.read_bytes() == before


def test_existing_keys_flags_blanks_comments_and_overrides_preserved(init, monkeypatch):
    original = ('# My local config\nMCP_API_KEY="my-secret" # keep\nEXA_API_KEY=\nEXA_ENABLED=true\n'
                'SEARXNG_ENABLED=false\nBRIDGE_CACHE_TTL=777\nCUSTOM_SETTING=hello\n'
                'SEARXNG_CHANNEL=old-tag\n')
    init.ENV_FILE.write_text(original)
    run(init, monkeypatch)
    out = init.ENV_FILE.read_text()
    for line in original.splitlines():
        if not line.startswith("SEARXNG_CHANNEL="):
            assert line in out
    assert f"SEARXNG_CHANNEL={init.parse_env_file(init.TEMPLATE)['SEARXNG_CHANNEL']}" in out
    assert "SEARXNG_CHANNEL=old-tag" not in out


def test_placeholders_in_existing_file_are_replaced(init, monkeypatch):
    """A copied .env.example must not keep its published secrets forever."""
    init.ENV_FILE.write_text(
        "MCP_API_KEY=change-me-init-will-generate # generated\n"
        "SEARXNG_SECRET_KEY=change-me-to-a-random-64-char-hex-string\n"
    )
    run(init, monkeypatch)
    values = init.parse_env_file(init.ENV_FILE)
    assert "change-me" not in values["MCP_API_KEY"]
    assert "change-me" not in values["SEARXNG_SECRET_KEY"]
    assert len(values["SEARXNG_SECRET_KEY"]) == 64
    assert "# generated" in init.ENV_FILE.read_text()


def test_ensure_does_not_touch_existing_file(init, monkeypatch):
    init.ENV_FILE.write_text("MCP_API_KEY=keep\nSEARXNG_CHANNEL=old\n")
    original = init.ENV_FILE.read_bytes()
    run(init, monkeypatch, "--ensure")
    assert init.ENV_FILE.read_bytes() == original


def test_version_refresh_preserves_inline_comment(init, monkeypatch):
    init.ENV_FILE.write_text('export SEARXNG_CHANNEL="old" # managed pin\n')
    run(init, monkeypatch)
    expected = init.parse_env_file(init.TEMPLATE)["SEARXNG_CHANNEL"]
    assert f'export SEARXNG_CHANNEL={expected} # managed pin' in init.ENV_FILE.read_text()


def test_compaction_backs_up_and_preserves_explicit_choices(init, monkeypatch):
    original = ('MCP_API_KEY=keep\nEXA_API_KEY=keep-exa\nEXA_ENABLED=true\n'
                'SEARXNG_ENABLED=false\nSEARCH_FALLBACK_BROWSER=true\nHTTP_FASTPATH=true\n'
                'CAMOUFOX_ISOLATE_CONTEXTS=true\nBRIDGE_CACHE_TTL=300\nBRIDGE_CACHE_MAX=42\n'
                'CUSTOM_SETTING=hello\n')
    init.ENV_FILE.write_text(original)
    run(init, monkeypatch, "--compact")
    values = init.parse_env_file(init.ENV_FILE)
    assert "BRIDGE_CACHE_TTL" not in values
    for key, value in {"MCP_API_KEY": "keep", "EXA_API_KEY": "keep-exa", "EXA_ENABLED": "true",
                       "SEARXNG_ENABLED": "false", "SEARCH_FALLBACK_BROWSER": "true", "HTTP_FASTPATH": "true",
                       "CAMOUFOX_ISOLATE_CONTEXTS": "true", "BRIDGE_CACHE_MAX": "42", "CUSTOM_SETTING": "hello"}.items():
        assert values[key] == value
    backups = list(init.ENV_FILE.parent.glob(".env.backup-*"))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert backups[0].stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("existing", [False, True])
def test_dry_run_never_writes_or_prints_secrets(init, monkeypatch, capsys, existing):
    if existing:
        init.ENV_FILE.write_text("MCP_API_KEY=super-secret\nBRIDGE_CACHE_TTL=300\n")
    before = init.ENV_FILE.read_bytes() if existing else None
    run(init, monkeypatch, "--compact", "--dry-run")
    assert "super-secret" not in capsys.readouterr().out
    assert not list(init.ENV_FILE.parent.glob(".env.backup-*"))
    assert (init.ENV_FILE.read_bytes() if init.ENV_FILE.exists() else None) == before


def test_runtime_defaults_match_removable_template_defaults(init):
    """Compaction must not silently change Compose values by removing a key."""
    compose = (ROOT / "podman-compose.yml").read_text()
    defaults = dict(re.findall(r"\$\{([A-Z_]+):-([^}]*)\}", compose))
    advanced = init.parse_env_file(init.ADVANCED_TEMPLATE)
    _, removed = init.compact_values(advanced)
    for key in removed:
        assert key in defaults, f"No Compose default for removable {key}"
        assert defaults[key] == advanced[key], f"Default drift for {key}"


def test_image_pins_match_both_templates_and_compose(init):
    compact = init.parse_env_file(init.TEMPLATE)
    advanced = init.parse_env_file(init.ADVANCED_TEMPLATE)
    for key in init.VERSIONED:
        assert compact[key] == advanced[key]
        assert f"${{{key}:-{compact[key]}}}" in (ROOT / "podman-compose.yml").read_text()


# ---------------------------------------------------------------------------
#  dotenv-style value cleaning (inline comments, quotes, whitespace)
# ---------------------------------------------------------------------------

def test_parse_env_file_strips_inline_comments_and_whitespace(init, tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "PORT_BRIDGE=8000 # inline comment\n"
        "QUOTED=\"value with # hash\"\n"
        "SINGLE='raw # value'\n"
        "NOISE=value#notcomment\n"
        "SPACED=  trimmed  \n"
        "EMPTY=\n"
    )
    values = init.parse_env_file(env)
    assert values["PORT_BRIDGE"] == "8000"          # " #..." is a comment
    assert values["QUOTED"] == "value with # hash"  # quoted contents verbatim
    assert values["SINGLE"] == "raw # value"
    assert values["NOISE"] == "value#notcomment"    # '#' without space is part of the value
    assert values["SPACED"] == "trimmed"
    assert values["EMPTY"] == ""


def test_format_value_round_trips_through_parse(init, tmp_path):
    """Values that need quoting survive a write-back -> parse round-trip;
    values that don't stay bare so re-rendering is a no-op."""
    env = tmp_path / ".env"
    cases = {"PLAIN": "abc123", "SPACED": "two words", "HASH": "a # b", "EMPTY": ""}
    env.write_text("".join(f"{k}={init._format_value(v)}\n" for k, v in cases.items()))
    assert init.parse_env_file(env) == cases
    # Bare values are not needlessly quoted (file stability across `make init`).
    assert "PLAIN=abc123\n" in env.read_text()
    assert "EMPTY=\n" in env.read_text()


def test_get_prints_cleaned_value_without_modifying_env(init, monkeypatch, capsys):
    init.ENV_FILE.write_text(
        'PORT_BRIDGE="8000" # inline comment\n'
        "MCP_API_KEY='raw # secret'\n"
        "EMPTY=\n"
    )
    before = init.ENV_FILE.read_bytes()
    run(init, monkeypatch, "--get", "PORT_BRIDGE")
    assert capsys.readouterr().out.strip() == "8000"
    run(init, monkeypatch, "--get", "MCP_API_KEY")
    assert capsys.readouterr().out.strip() == "raw # secret"
    assert init.ENV_FILE.read_bytes() == before


def test_get_missing_key_or_file_fails_cleanly(init, monkeypatch):
    with pytest.raises(SystemExit):
        run(init, monkeypatch, "--get", "PORT_BRIDGE")
    init.ENV_FILE.write_text("PORT_BRIDGE=8000\n")
    with pytest.raises(SystemExit):
        run(init, monkeypatch, "--get", "NO_SUCH_KEY")


def test_render_of_example_template_is_stable(init):
    """Rendering the shipped .env.example with its own values (secrets aside)
    must not churn: inline-comment/whitespace cleaning made this exact."""
    values = init.parse_env_file(init.TEMPLATE)
    lines, _generated, _added, _updated = init.render(values)
    rendered = "".join(lines)
    original = init.TEMPLATE.read_text()
    # GENERATED keys legitimately differ (placeholders -> fresh secrets);
    # every other line must be byte-identical.
    generated_keys = set(init.GENERATED)
    for rendered_line, original_line in zip(rendered.splitlines(), original.splitlines()):
        key = rendered_line.split("=", 1)[0]
        if key in generated_keys:
            continue
        assert rendered_line == original_line, f"churn on {key!r}: {original_line!r} -> {rendered_line!r}"
