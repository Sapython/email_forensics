"""Celery app for ``backend-orchestrator``.

The compose stack starts this with:

    celery -A app.worker:celery_app worker --beat -Q orchestration
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from celery import chain
from email_forensics_kit import create_celery_app
from email_forensics_kit.storage import get_json_object, parsed_message_key
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.ingestion.sync import RetryableSyncError, mark_job_failed, run_sync_job
from app.models import ImportedMessage, ImportJob, MailboxConnection

logger = logging.getLogger(__name__)

SYNC_INTERVAL = timedelta(minutes=15)
ACTIVE_IMPORT_STATUSES = ("pending_dispatch", "queued", "running")

celery_app = create_celery_app("backend-orchestrator", default_queue="orchestration")
celery_app.conf.beat_schedule = {
    "check-for-due-mailbox-syncs": {
        "task": "orchestration.sync_all_connections",
        "schedule": 60.0,
    },
    "recover-pending-parses-every-5-minutes": {
        "task": "orchestration.recover_pending_parses",
        "schedule": 300.0,
    },
}


@celery_app.task(name="orchestration.ping")
def ping() -> dict[str, str]:
    return {"status": "ok", "service": "backend-orchestrator"}


@celery_app.task(name="orchestration.request_parse")
def request_parse(imported_message_id: str) -> None:
    """Start runner_email parse -> backend finalize for one stored raw message."""

    with SessionLocal() as session:
        row = session.get(ImportedMessage, imported_message_id)
        if row is None:
            return
        investigation_id, object_key = row.investigation_id, row.minio_key

    parse_sig = celery_app.signature(
        "runner_email.parse_email_object",
        args=[investigation_id, object_key],
    ).set(queue="runner_email")
    finalize_sig = finalize_parsed.s(imported_message_id).set(queue="orchestration")
    chain(parse_sig, finalize_sig).apply_async()


@celery_app.task(name="orchestration.finalize_parsed")
def finalize_parsed(result: dict | None, imported_message_id: str) -> None:
    """Persist runner-email parse output, or the failure, on the message row."""

    with SessionLocal() as session:
        row = session.get(ImportedMessage, imported_message_id)
        if row is None:
            return
        if not isinstance(result, dict) or not result.get("ok"):
            row.parse_status = "failed"
            error = result.get("error") if isinstance(result, dict) else "parse failed"
            row.parse_error = str(error or "parse failed")[:2000]
        else:
            # The runner stored the parsed summary in MinIO instead of sending
            # message bodies through Celery results/logs.
            email = get_json_object(
                parsed_message_key(row.investigation_id, row.sha256)
            )
            row.parse_status = "parsed"
            row.parse_error = None
            row.subject = email.get("subject") or None
            row.from_address = email.get("from_address") or None
            row.parsed = email
            if not row.internet_message_id:
                headers = email.get("headers") or {}
                row.internet_message_id = headers.get("message-id") or None
        session.commit()


@celery_app.task(bind=True, name="orchestration.sync_connection", max_retries=5)
def sync_connection(self, job_id: str) -> None:
    """Run a mailbox sync job, retrying transient provider/network failures."""

    try:
        run_sync_job(job_id)
    except RetryableSyncError as exc:
        if self.request.retries >= self.max_retries:
            mark_job_failed(job_id, str(exc))
            raise
        countdown = min(60 * (2 ** self.request.retries), 900)
        raise self.retry(exc=exc, countdown=countdown)


def create_sync_job(
    session: Session, connection: MailboxConnection, investigation_id: str
) -> ImportJob:
    job = ImportJob(
        connection_id=connection.id,
        investigation_id=investigation_id,
        mode="incremental" if connection.cursor else "initial",
        status="pending_dispatch",
    )
    session.add(job)
    return job


def active_import_job(session: Session, connection_id: str) -> ImportJob | None:
    return session.scalar(
        select(ImportJob)
        .where(
            ImportJob.connection_id == connection_id,
            ImportJob.status.in_(ACTIVE_IMPORT_STATUSES),
        )
        .order_by(ImportJob.created_at.desc())
        .limit(1)
    )


def dispatch_sync_job(job_id: str) -> bool:
    """Publish a saved job; keep it pending if the broker is unavailable."""
    with SessionLocal.begin() as session:
        job = session.get(ImportJob, job_id, with_for_update=True)
        if job is None or job.status != "pending_dispatch":
            return False
        try:
            sync_connection.delay(job_id)
        except Exception:
            logger.warning("could not enqueue import job %s; will retry", job_id)
            return False
        job.status = "queued"
        return True


@celery_app.task(name="orchestration.sync_all_connections")
def sync_all_connections() -> int:
    """Retry unpublished jobs and queue due mailbox syncs."""
    cutoff = datetime.now(UTC) - SYNC_INTERVAL
    with SessionLocal.begin() as session:
        pending_ids = list(
            session.scalars(
                select(ImportJob.id).where(ImportJob.status == "pending_dispatch")
            )
        )
        connections = session.scalars(
            select(MailboxConnection)
            .where(
                MailboxConnection.status == "active",
                MailboxConnection.investigation_id.is_not(None),
                or_(
                    MailboxConnection.last_synced_at.is_(None),
                    MailboxConnection.last_synced_at <= cutoff,
                ),
            )
            .with_for_update(skip_locked=True)
        ).all()
        new_jobs = []
        for connection in connections:
            recent_or_active = session.scalar(
                select(ImportJob.id)
                .where(
                    ImportJob.connection_id == connection.id,
                    or_(
                        ImportJob.status.in_(ACTIVE_IMPORT_STATUSES),
                        ImportJob.finished_at > cutoff,
                    ),
                )
                .limit(1)
            )
            if recent_or_active is None and connection.investigation_id:
                new_jobs.append(
                    create_sync_job(session, connection, connection.investigation_id)
                )
        session.flush()
        pending_ids.extend(job.id for job in new_jobs)
    return sum(dispatch_sync_job(job_id) for job_id in pending_ids)


@celery_app.task(name="orchestration.recover_pending_parses")
def recover_pending_parses() -> int:
    """Re-enqueue rows left pending when the broker or runner was unavailable."""

    cutoff = datetime.now(UTC) - timedelta(minutes=2)
    with SessionLocal() as session:
        rows = session.scalars(
            select(ImportedMessage)
            .where(
                ImportedMessage.parse_status == "pending",
                ImportedMessage.created_at < cutoff,
            )
            .order_by(ImportedMessage.created_at)
            .limit(100)
        ).all()
        message_ids = [row.id for row in rows]
    for message_id in message_ids:
        request_parse.delay(message_id)
    if message_ids:
        logger.info("re-enqueued %s pending email parse task(s)", len(message_ids))
    return len(message_ids)
