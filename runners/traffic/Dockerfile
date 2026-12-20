# syntax=docker/dockerfile:1.7
# Build context: repository root.

FROM debian:bookworm-slim AS prod
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
# Workbench: install tshark, zeek and suricata here when the traffic pipeline lands.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY packages/contracts /tmp/packages/contracts
COPY packages/service_kit /tmp/packages/service_kit
COPY runners/traffic /app
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir /tmp/packages/contracts /tmp/packages/service_kit /app
ENV PATH="/opt/venv/bin:${PATH}"
USER 10001
CMD ["python", "-m", "celery", "-A", "app.worker:celery_app", "worker", "-Q", "runner_traffic", "--loglevel=INFO"]

FROM prod AS dev
