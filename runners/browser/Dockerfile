# syntax=docker/dockerfile:1.7
# Build context: repository root.

FROM mcr.microsoft.com/playwright/python:v1.66.0-noble AS dev
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY packages/contracts /tmp/packages/contracts
COPY packages/service_kit /tmp/packages/service_kit
COPY runners/browser /app
RUN pip install /tmp/packages/contracts /tmp/packages/service_kit -e /app
CMD ["python", "-m", "celery", "-A", "app.worker:celery_app", "worker", "-Q", "runner_browser", "--loglevel=INFO"]

FROM mcr.microsoft.com/playwright/python:v1.66.0-noble AS prod
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY packages/contracts /tmp/packages/contracts
COPY packages/service_kit /tmp/packages/service_kit
COPY runners/browser /app
RUN pip install --no-cache-dir /tmp/packages/contracts /tmp/packages/service_kit /app
CMD ["python", "-m", "celery", "-A", "app.worker:celery_app", "worker", "-Q", "runner_browser", "--loglevel=INFO"]
