"""Checks for environment and Docker-secret helpers."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from email_forensics_kit import (
    ConfigError,
    create_celery_app,
    env_or_file,
    postgres_url,
    rabbitmq_url,
    read_secret,
    redis_url,
)


def test_read_secret_strips_trailing_newlines(tmp_path: Path) -> None:
    secret = tmp_path / "password"
    secret.write_text("s3cret\n")
    assert read_secret(secret) == "s3cret"


def test_read_secret_rejects_empty_file(tmp_path: Path) -> None:
    secret = tmp_path / "empty"
    secret.write_text("\n")
    with pytest.raises(ConfigError):
        read_secret(secret)
    assert read_secret(secret, allow_empty=True) == ""


def test_env_or_file_prefers_secret_file(tmp_path: Path) -> None:
    secret = tmp_path / "password"
    secret.write_text("from-file\n")
    with patch.dict(
        os.environ,
        {"DEMO_PASSWORD": "from-env", "DEMO_PASSWORD_FILE": str(secret)},
        clear=False,
    ):
        assert env_or_file("DEMO_PASSWORD") == "from-file"


def test_rabbitmq_and_redis_urls_use_secret_files(tmp_path: Path) -> None:
    rabbit = tmp_path / "rabbit_password"
    rabbit.write_text("rabbit/secret\n")
    redis = tmp_path / "redis_password"
    redis.write_text("redis-secret\n")
    with patch.dict(
        os.environ,
        {
            "RABBITMQ_HOST": "rabbitmq",
            "RABBITMQ_PORT": "5672",
            "RABBITMQ_USER": "emailforensics",
            "RABBITMQ_PASSWORD": "ignored",
            "RABBITMQ_PASSWORD_FILE": str(rabbit),
            "REDIS_HOST": "redis",
            "REDIS_PORT": "6379",
            "REDIS_PASSWORD": "ignored",
            "REDIS_PASSWORD_FILE": str(redis),
        },
        clear=False,
    ):
        assert (
            rabbitmq_url()
            == "amqp://emailforensics:rabbit%2Fsecret@rabbitmq:5672//"
        )
        assert redis_url() == "redis://:redis-secret@redis:6379/1"
        assert redis_url(db=0) == "redis://:redis-secret@redis:6379/0"


def test_postgres_url_uses_secret_file(tmp_path: Path) -> None:
    secret = tmp_path / "postgres_password"
    secret.write_text("p@ss/word\n")
    with patch.dict(
        os.environ,
        {
            "POSTGRES_HOST": "postgres",
            "POSTGRES_PORT": "5432",
            "POSTGRES_DB": "emailforensic",
            "POSTGRES_USER": "emailforensic",
            "POSTGRES_PASSWORD": "ignored",
            "POSTGRES_PASSWORD_FILE": str(secret),
        },
        clear=False,
    ):
        assert (
            postgres_url()
            == "postgresql+psycopg://emailforensic:p%40ss%2Fword@postgres:5432/emailforensic"
        )


def test_celery_app_uses_default_queue() -> None:
    app = create_celery_app("demo-service", default_queue="demo_queue")
    assert app.main == "demo-service"
    assert app.conf.task_default_queue == "demo_queue"
    assert app.conf.task_serializer == "json"
