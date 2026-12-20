"""Environment and secret-file helpers.

Production containers receive credentials as Docker secrets referenced by
``*_FILE`` variables. ``env_or_file`` handles both development (plain env) and
production (file-backed secret) without services caring which one is active.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from celery import Celery


class ConfigError(RuntimeError):
    """Raised when required configuration or a secret file cannot be read."""


def env(name: str, default: str | None = None) -> str | None:
    """Return an environment variable, treating an empty value as unset."""

    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def env_int(name: str, default: int) -> int:
    value = env(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from exc


def env_bool(name: str, default: bool = False) -> bool:
    value = env(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean, got {value!r}")


def read_secret(path: str | os.PathLike[str], *, allow_empty: bool = False) -> str:
    """Read a Docker secret file and strip trailing newlines."""

    secret_path = Path(path)
    try:
        value = secret_path.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        raise ConfigError(f"Cannot read secret file {secret_path}: {exc}") from exc
    if not value and not allow_empty:
        raise ConfigError(f"Secret file {secret_path} is empty")
    return value


def env_or_file(name: str, default: str | None = None) -> str | None:
    """Resolve ``<name>_FILE`` first, then ``<name>``, then ``default``.

    The file form wins when both are set, matching the convention used by the
    official container images in this stack.
    """

    file_path = env(f"{name}_FILE")
    if file_path is not None:
        return read_secret(file_path)
    return env(name, default)


def _quote(value: str) -> str:
    return quote(value, safe="")


def rabbitmq_url() -> str:
    host = env("RABBITMQ_HOST", "localhost")
    port = env_int("RABBITMQ_PORT", 5672)
    user = env("RABBITMQ_USER", "guest") or "guest"
    password = env_or_file("RABBITMQ_PASSWORD", "guest") or ""
    return f"amqp://{_quote(user)}:{_quote(password)}@{host}:{port}//"


def redis_url(db: int | None = None) -> str:
    host = env("REDIS_HOST", "localhost")
    port = env_int("REDIS_PORT", 6379)
    database = env_int("CELERY_RESULT_DB", 1) if db is None else db
    password = env_or_file("REDIS_PASSWORD", "") or ""
    auth = f":{_quote(password)}@" if password else ""
    return f"redis://{auth}{host}:{port}/{database}"


def postgres_url() -> str:
    host = env("POSTGRES_HOST", "localhost") or "localhost"
    port = env_int("POSTGRES_PORT", 5432)
    database = env("POSTGRES_DB", "emailforensic") or "emailforensic"
    user = env("POSTGRES_USER", "emailforensic") or "emailforensic"
    password = env_or_file("POSTGRES_PASSWORD", "") or ""
    return (
        f"postgresql+psycopg://{_quote(user)}:{_quote(password)}"
        f"@{host}:{port}/{_quote(database)}"
    )


def create_celery_app(service_name: str, *, default_queue: str, **config: Any) -> Celery:
    """Create a Celery app wired to the stack's RabbitMQ broker and Redis backend."""

    app = Celery(service_name, broker=rabbitmq_url(), backend=redis_url())
    app.conf.update(
        task_default_queue=default_queue,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        broker_connection_retry_on_startup=True,
        task_track_started=True,
        worker_hijack_root_logger=False,
        **config,
    )
    return app
