"""Cross-file pin synchronization guards.

AGENTS.md mandates that several pins live in more than one file and must be
bumped together (e.g. the Playwright client/server parity pair, the Python
base image across the three Dockerfiles). Nothing else catches drift — a
mismatch here means runtime breakage (HTTP 428 on the Playwright websocket)
or non-reproducible builds. These tests make the duplication enforceable.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _pinned(text: str, package: str) -> set[str]:
    """All `package==X.Y.Z` style pins found in text."""
    return set(re.findall(rf"{re.escape(package)}==([0-9][^\"'\s,)]*)", text))


def test_playwright_pins_match_between_bridge_and_camoufox():
    """Playwright enforces client/server minor-version parity (HTTP 428 on
    mismatch); the bridge pin and the camoufox image pin must be identical."""
    bridge = _read("bridge/pyproject.toml")
    camoufox = _read("camoufox/Dockerfile")
    bridge_pins = _pinned(bridge, "playwright")
    camoufox_pins = _pinned(camoufox, "playwright")
    assert bridge_pins, "no playwright pin found in bridge/pyproject.toml"
    assert camoufox_pins, "no playwright pin found in camoufox/Dockerfile"
    assert bridge_pins == camoufox_pins, (
        f"playwright pin drift: bridge={bridge_pins} camoufox={camoufox_pins} "
        "(AGENTS.md: bump both together)"
    )


def test_pyyaml_pin_matches_between_bridge_and_apple_adapter():
    """scripts/apple_compose.py bootstraps PyYAML with a mirror of the
    bridge pin; drift silently strands the Apple adapter on an old version."""
    bridge = _read("bridge/pyproject.toml")
    adapter = _read("scripts/apple_compose.py")
    bridge_pins = _pinned(bridge, "PyYAML")
    adapter_pins = _pinned(adapter, "PyYAML")
    assert bridge_pins, "no PyYAML pin found in bridge/pyproject.toml"
    assert adapter_pins, "no PYAML_PIN found in scripts/apple_compose.py"
    ci_pins = _pinned(_read(".github/workflows/ci.yml"), "PyYAML")
    assert bridge_pins == adapter_pins == ci_pins, (
        f"PyYAML pin drift: bridge={bridge_pins} adapter={adapter_pins} ci={ci_pins}"
    )


def test_python_base_image_pinned_identically_everywhere():
    """The three Dockerfiles and the Makefile `update` pull must reference
    the same patch-pinned base image (reproducible builds, AGENTS.md item 2)."""
    expected: set[str] = set()
    for rel in ("bridge/Dockerfile", "mcp/Dockerfile", "camoufox/Dockerfile"):
        match = re.search(r"^FROM (python:[0-9][^@\s]*)", _read(rel), re.MULTILINE)
        assert match, f"no pinned python base image found in {rel}"
        expected.add(match.group(1))
    makefile = _read("Makefile")
    pull = re.search(r"docker\.io/library/(python:[0-9][^\s]*)", makefile)
    assert pull, "no python base image pull found in Makefile `update` target"
    expected.add(pull.group(1))
    assert len(expected) == 1, f"python base image drift across files: {sorted(expected)}"


def test_pytest_pin_matches_between_images_and_bridge_dev_extra():
    """pytest ships in both images solely for the in-container `make test-unit`
    workflow; keep the pins aligned with the bridge dev extra."""
    pins = set()
    for rel in ("bridge/pyproject.toml", "bridge/Dockerfile", "mcp/Dockerfile", ".github/workflows/ci.yml"):
        pins |= _pinned(_read(rel), "pytest")
    assert len(pins) == 1, f"pytest pin drift across files: {sorted(pins)}"
