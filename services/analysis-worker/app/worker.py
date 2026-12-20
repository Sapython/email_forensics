"""Celery tasks for analysis-worker."""

from __future__ import annotations

from typing import Any

from email_forensics_kit import create_celery_app

from app.service import analyze

celery_app = create_celery_app("analysis-worker", default_queue="analysis")


@celery_app.task(name="analysis.analyze")
def analyze_task(
    investigation_id: str,
    artifact_uris: list[str] | None = None,
    parameters: dict[str, str] | None = None,
) -> dict[str, Any]:
    result = analyze(investigation_id, artifact_uris or [], parameters or {})
    return {"ok": True, **result}
