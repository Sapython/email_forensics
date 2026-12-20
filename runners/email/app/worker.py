"""Celery tasks for runner-email."""

from __future__ import annotations

import base64
from typing import Any

from email_forensics_kit import create_celery_app

from app.service import parse_email, summary

celery_app = create_celery_app("runner-email", default_queue="runner_email")


@celery_app.task(name="runner_email.parse_email")
def parse_email_task(
    investigation_id: str, raw_message_b64: str
) -> dict[str, Any]:
    raw_message = base64.b64decode(raw_message_b64.encode("ascii"))
    parsed = parse_email(investigation_id, raw_message)
    return {"ok": True, "email": summary(parsed)}
