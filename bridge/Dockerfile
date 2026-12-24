# Pinned to the patch tag (not the floating 3.12-slim): two build days must
# not produce different images. Bump deliberately — keep in sync with
# camoufox/Dockerfile, mcp/Dockerfile and the Makefile `update` target
# (tests/test_pin_sync.py enforces this).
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

# System deps: ca-certificates + curl for healthchecks, plus
# the remote Playwright client needs no local browser runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Upgrade the base image's pip: the slim base ships an old pip missing the
# 2026 security fixes (PYSEC-2026-196/1795/1796/2875/2876). pip is build-time
# only, so this is hardening, not a runtime dependency change.
RUN pip install --no-cache-dir -U pip

# Copy the source FIRST, then install: the previous editable install ran
# before the package source existed in the image and only worked by
# hatchling tolerance. A regular install keeps the runtime set clean.
COPY pyproject.toml ./
COPY bridge/ ./bridge/
COPY tests/ ./bridge/tests/
RUN pip install --no-cache-dir .

# NOTE: We do NOT run `playwright install` — the bridge connects to the
# Camoufox container over Playwright websocket, so it only needs
# the Playwright Python client, not local browser binaries.

# pytest is NOT a runtime dependency. It ships as an explicit, pinned test
# affordance so `make test-unit` can run the suite inside the deployed image
# (AGENTS.md workflow) without dev extras becoming part of the runtime set.
# Keep the pin in sync with the dev extra in pyproject.toml.
RUN pip install --no-cache-dir pytest==9.2.0

RUN chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# Healthcheck: hit the FastAPI /health endpoint
HEALTHCHECK --interval=60s --timeout=5s --retries=3 --start-period=15s \
    CMD curl -sf http://localhost:8000/health || exit 1

# Run the module entrypoint so LOG_LEVEL controls Uvicorn and access logging
# stays off (bridge.main logs requests itself through the redacting logger).
CMD ["python", "-m", "bridge.main"]
