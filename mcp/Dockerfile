# Pinned to the patch tag (not the floating 3.12-slim): two build days must
# not produce different images. Bump deliberately — keep in sync with
# bridge/Dockerfile, camoufox/Dockerfile and the Makefile `update` target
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

# Upgrade the base image's pip: python:3.12-slim ships an old pip missing the
# 2026 security fixes (PYSEC-2026-196/1795/1796/2875/2876). Build-time only.
RUN pip install --no-cache-dir -U pip

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && \
    pip install --no-cache-dir pytest==9.2.0

COPY server.py .
COPY tests/ ./tests/

RUN chown -R appuser:appuser /app
USER appuser

EXPOSE 9100

# Run the module entrypoint so LOG_LEVEL controls Uvicorn and access logging
# stays off (the ASGI router logs /mcp requests itself through the redacting logger).
CMD ["python", "server.py"]
