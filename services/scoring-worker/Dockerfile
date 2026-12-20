# syntax=docker/dockerfile:1.7
# Build context: repository root.

FROM python:3.12-bookworm AS dev
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY packages/contracts /tmp/packages/contracts
COPY packages/service_kit /tmp/packages/service_kit
COPY services/scoring-worker /app
RUN pip install /tmp/packages/contracts /tmp/packages/service_kit -e /app
CMD ["python", "-m", "celery", "-A", "app.worker:celery_app", "worker", "-Q", "scoring", "--loglevel=INFO"]

# Distroless Python 3.11 runtime. Packages are built against the matching
# Python ABI in the builder stage and copied into the nonroot image.
FROM python:3.11-bookworm AS builder
ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY packages/contracts /build/packages/contracts
COPY packages/service_kit /build/packages/service_kit
COPY services/scoring-worker /build/service
RUN pip install --prefix=/install /build/packages/contracts /build/packages/service_kit /build/service

FROM gcr.io/distroless/python3-debian12:nonroot AS prod
WORKDIR /app
COPY --from=builder /install/lib/python3.11/site-packages /opt/python-packages
ENV PYTHONPATH=/opt/python-packages:/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/usr/bin/python3.11"]
