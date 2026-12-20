"""Celery tasks for runner-email."""

from __future__ import annotations

import base64
from typing import Any

from email_forensics_kit import create_celery_app
from email_forensics_kit.storage import (
    get_raw_message,
    parsed_message_key,
    put_json_object,
    sha256_hex,
)

from app.service import parse_email, summary

celery_app = create_celery_app("runner-email", default_queue="runner_email")


@celery_app.task(name="runner_email.parse_email")
def parse_email_task(
    investigation_id: str, raw_message_b64: str
) -> dict[str, Any]:
    raw_message = base64.b64decode(raw_message_b64.encode("ascii"))
    parsed = parse_email(investigation_id, raw_message)
    return {"ok": True, "email": summary(parsed)}


@celery_app.task(name="runner_email.parse_email_object")
def parse_email_object_task(
    investigation_id: str, object_key: str
) -> dict[str, Any]:
    """Parse a raw .eml from MinIO and store its JSON summary back in MinIO.

    Only a tiny status dict crosses Celery/RabbitMQ/Redis. Returning the parsed
    summary directly would put message bodies into Celery's result log lines.
    """

    try:
        raw_message = get_raw_message(object_key)
        parsed = parse_email(investigation_id, raw_message)
        parsed_key = parsed_message_key(investigation_id, sha256_hex(raw_message))
        put_json_object(parsed_key, summary(parsed))
    except Exception as exc:  # noqa: BLE001 - report failure to the finalize task
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True}
