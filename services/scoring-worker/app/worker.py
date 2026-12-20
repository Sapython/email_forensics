"""Celery tasks for scoring-worker."""

from __future__ import annotations

from typing import Any

from email_forensics_kit import create_celery_app

from app.service import score

celery_app = create_celery_app("scoring-worker", default_queue="scoring")


@celery_app.task(name="scoring.score")
def score_task(
    investigation_id: str,
    findings: list[dict[str, Any]] | None = None,
    network_observations: list[dict[str, Any]] | None = None,
    attachment_findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    result = score(
        investigation_id,
        findings or [],
        network_observations or [],
        attachment_findings or [],
    )
    return {"ok": True, **result}
