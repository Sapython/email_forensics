# syntax=docker/dockerfile:1.7
# Build context: repository root.

FROM python:3.12-bookworm AS dev
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY packages/contracts /tmp/packages/contracts
COPY packages/service_kit /tmp/packages/service_kit
COPY runners/attachment /app
RUN pip install /tmp/packages/contracts /tmp/packages/service_kit -e /app
CMD ["python", "-m", "celery", "-A", "app.worker:celery_app", "worker", "-Q", "runner_attachment", "--loglevel=INFO"]

FROM python:3.12-slim-bookworm AS prod
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY packages/contracts /tmp/packages/contracts
COPY packages/service_kit /tmp/packages/service_kit
COPY runners/attachment /app
RUN pip install --no-cache-dir /tmp/packages/contracts /tmp/packages/service_kit /app
USER 10001
CMD ["python", "-m", "celery", "-A", "app.worker:celery_app", "worker", "-Q", "runner_attachment", "--loglevel=INFO"]
