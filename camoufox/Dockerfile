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

# Pin the Camoucat python package (formerly Camoufox) AND the browser build so
# image builds are reproducible: the installer syncs metadata and fetches
# exactly one release from the project's GitHub releases at build time — never
# at container start.
# playwright is pinned to the same minor as bridge/pyproject.toml: Playwright's
# remote protocol enforces client/server minor-version parity (HTTP 428 on
# mismatch), and camoucat 0.5.12 (camoucore 0.8.3) requires playwright <1.63.
ARG CAMOUCAT_PKG_VERSION=0.5.12
# Pinned to the current official (non-prerelease) build, matching the
# browser-pin.json shipped with camoucat 0.5.12 and paired with the playwright
# 1.62.0 driver below (camoucore requires <1.63).
ARG CAMOUCAT_BROWSER_VERSION=159.0-beta.48
# camoucat installs the browser under XDG_CACHE_HOME (platformdirs) — a fixed
# shared path so the build-time fetch as root is visible to appuser at runtime.
ENV XDG_CACHE_HOME=/opt/camoufox-cache
# [geoip] enables GeoIP-consistent fingerprints when a proxy is configured
# (timezone/locale/lat-lon matched to the proxy's egress IP). The GeoIP DB is
# warmed here at build time — never downloaded at container start. camoucore
# auto-refreshes it when its mtime is older than a day, so pin the mtime
# forward (2038-01-01, the same signed-32-bit ceiling fpgen uses) to keep
# runtime launches network-free.
# The CLI can report pin/download errors with exit 0; assert the installed pin.
COPY install_browser.py /app/install_browser.py
RUN pip install --no-cache-dir \
        "camoucat[geoip]==${CAMOUCAT_PKG_VERSION}" \
        "playwright==1.62.0" \
    && EXPECTED_BROWSER_VERSION="${CAMOUCAT_BROWSER_VERSION}" python /app/install_browser.py \
    && python -c "import os; from camoucore.geolocation import download_mmdb, get_mmdb_path; download_mmdb(); os.utime(get_mmdb_path(), (2145916800, 2145916800))" \
    && camoucat_path="$(python -c 'from camoucat.pkgman import INSTALL_DIR; print(INSTALL_DIR)')" \
    && geoip_dir="$(python -c 'from camoucore.geolocation import GEOIP_DIR; print(GEOIP_DIR)')" \
    && chmod -R a+rX "$camoucat_path" "$geoip_dir" \
    && chown -R appuser:appuser "$camoucat_path" "$geoip_dir"

# camoucat browser releases bundle the default addons (uBlock Origin) under
# addons/ beside the binary — no separate addon warmup exists. The chmod/chown
# above already makes the bundled addons readable.

# camoucat fetches the fpgen fingerprint model into site-packages at startup
# unless installed — bake it in here (never at container start) and hand it to
# appuser, whose writability the launcher asserts (FpgenModelError).
RUN python -c "from camoucore.fpgen_model import ensure_fpgen_model; ensure_fpgen_model()" \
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
