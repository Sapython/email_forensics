"""Celery app for ``backend-orchestrator``.

The compose stack starts this with:

    celery -A app.worker:celery_app worker --beat -Q orchestration
"""

from __future__ import annotations

from email_forensics_kit import create_celery_app

celery_app = create_celery_app("backend-orchestrator", default_queue="orchestration")


@celery_app.task(name="orchestration.ping")
def ping() -> dict[str, str]:
    return {"status": "ok", "service": "backend-orchestrator"}
