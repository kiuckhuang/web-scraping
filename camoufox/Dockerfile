# Camoufox — anti-detect Firefox (patched at the C++ level), served over
# Playwright's websocket protocol; the stack's browser engine.
# Base image pinned to the patch tag (not the floating 3.12-slim); keep in
# sync with bridge/Dockerfile, mcp/Dockerfile and the Makefile `update`
# target (tests/test_pin_sync.py enforces this).
FROM python:3.12.16-slim

ARG APP_UID=1000
ARG APP_GID=1000

# The GID may collide with a system group in the base image (e.g. macOS host
# IDs where GID 20 = dialout on Debian) — fall back to an auto-assigned GID
# in that case; the UID itself must stay free.
RUN test "${APP_UID}" -ne 0 && test "${APP_GID}" -ne 0 && \
    (groupadd -g "${APP_GID}" appuser || groupadd appuser) && \
    useradd -u "${APP_UID}" -g appuser -m appuser

WORKDIR /app

# Upgrade the base image's pip (same rationale as the bridge/mcp images).
RUN pip install --no-cache-dir -U pip

# Pin the camoufox python package AND the browser build so image builds are
# reproducible: camoufox set <specifier> + fetch download exactly one release
# from the project's GitHub releases at build time — never at container start.
# playwright is pinned to the same minor as bridge/pyproject.toml: Playwright's
# remote protocol enforces client/server minor-version parity (HTTP 428 on
# mismatch), and camoufox 0.5.9 requires playwright <1.63.
ARG CAMOUFOX_PKG_VERSION=0.5.9
# Pinned to the current official (non-prerelease) build. It is one step ahead
# of the build camoufox 0.5.9 stamps in browser-pin.json (158.0.1-beta.41, and
# the package warns on other builds), so this pin was verified end-to-end
# against the pkg + playwright 1.62.0: WS connect, proxy navigation and UA
# spoofing (rv:159.0) all work. Re-verify the same way when bumping again.
ARG CAMOUFOX_BROWSER_VERSION=159.0-beta.43
# camoufox installs the browser under XDG_CACHE_HOME (platformdirs) — a fixed
# shared path so the build-time fetch as root is visible to appuser at runtime.
ENV XDG_CACHE_HOME=/opt/camoufox-cache
# [geoip] enables GeoIP-consistent fingerprints when a proxy is configured
# (timezone/locale/lat-lon matched to the proxy's egress IP). The MaxMind DB
# is warmed here at build time — never downloaded at container start.
# The CLI can report pin/download errors with exit 0; assert the installed pin.
COPY install_browser.py /app/install_browser.py
RUN pip install --no-cache-dir \
        "camoufox[geoip]==${CAMOUFOX_PKG_VERSION}" \
        "playwright==1.62.0" \
    && EXPECTED_BROWSER_VERSION="${CAMOUFOX_BROWSER_VERSION}" python /app/install_browser.py \
    && python -c "from camoufox.geolocation import download_mmdb; download_mmdb()" \
    && camoufox_path="$(python -c 'from camoufox.pkgman import INSTALL_DIR; print(INSTALL_DIR)')" \
    && chmod -R a+rX "$camoufox_path" \
    && chown -R appuser:appuser "$camoufox_path"

# camoufox 0.5.9+ browser releases bundle the default addons (uBlock Origin)
# under addons/ beside the binary — no separate addon warmup exists anymore
# (the 0.5.9b5-era maybe_download_addons API is gone). STEP 11's chmod/chown
# already makes the bundled addons readable.

# camoufox 0.5.9 fetches the fpgen fingerprint model into site-packages at
# startup unless installed — bake it in here (never at container start) and
# hand it to appuser, whose writability the launcher asserts (FpgenModelError).
RUN python -c "from camoufox.fpgen_model import ensure_fpgen_model; ensure_fpgen_model()" \
    && chown -R appuser:appuser "$(python -c 'import importlib.util, os; print(os.path.dirname(importlib.util.find_spec("fpgen").origin))')/data"

# Runtime libraries for the patched Firefox binary. playwright install-deps
# resolves the correct package names for the detected Debian release.
RUN python -m playwright install-deps firefox \
    && rm -rf /var/lib/apt/lists/*

COPY --chown=appuser:appuser launcher.py /app/launcher.py

USER appuser

EXPOSE 9222

# Healthcheck: the Playwright server has no HTTP endpoint, so probe the TCP
# listener directly.
HEALTHCHECK --interval=60s --timeout=5s --retries=5 --start-period=20s \
    CMD python -c "import socket; socket.create_connection(('127.0.0.1', 9222), timeout=3).close()"

CMD ["python", "launcher.py"]
