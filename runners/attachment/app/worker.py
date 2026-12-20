"""Celery tasks for runner-attachment."""

from __future__ import annotations

import base64
from typing import Any

from email_forensics_kit import create_celery_app

from app.service import analyze_attachment

celery_app = create_celery_app("runner-attachment", default_queue="runner_attachment")


@celery_app.task(name="runner_attachment.analyze_attachment")
def analyze_attachment_task(
    investigation_id: str,
    filename: str,
    content_type: str,
    content_b64: str,
) -> dict[str, Any]:
    content = base64.b64decode(content_b64.encode("ascii"))
    result = analyze_attachment(
        investigation_id, filename, content_type, content
    )
    return {"ok": True, **result}
