"""Idempotent ingestion of raw RFC 822 messages into MinIO and Postgres."""

from __future__ import annotations

from datetime import datetime

from email_forensics_kit.storage import put_raw_message, raw_message_key, sha256_hex
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import ImportedMessage


def enqueue_parse(imported_message_id: str) -> None:
    # Local import avoids a module cycle: worker -> ingestion.sync -> service.
    from app.worker import request_parse

    request_parse.delay(imported_message_id)


def _find_existing(
    session: Session,
    *,
    investigation_id: str,
    connection_id: str | None,
    provider_message_id: str | None,
    digest: str,
) -> ImportedMessage | None:
    existing = session.scalar(
        select(ImportedMessage).where(
            ImportedMessage.investigation_id == investigation_id,
            ImportedMessage.sha256 == digest,
        )
    )
    if existing is not None:
        return existing
    if connection_id and provider_message_id:
        return session.scalar(
            select(ImportedMessage).where(
                ImportedMessage.connection_id == connection_id,
                ImportedMessage.investigation_id == investigation_id,
                ImportedMessage.provider_message_id == provider_message_id,
            )
        )
    return None


def ingest_raw_message(
    session: Session,
    *,
    investigation_id: str,
    raw: bytes,
    connection_id: str | None = None,
    provider_message_id: str | None = None,
    internet_message_id: str | None = None,
    folder: str | None = None,
    received_at: datetime | None = None,
) -> tuple[ImportedMessage, bool]:
    """Store raw bytes + metadata and enqueue parsing. Returns (row, created)."""

    if not raw:
        raise ValueError("raw message is empty")
    digest = sha256_hex(raw)

    existing = _find_existing(
        session,
        investigation_id=investigation_id,
        connection_id=connection_id,
        provider_message_id=provider_message_id,
        digest=digest,
    )
    if existing is not None:
        if existing.parse_status == "failed":
            existing.parse_status = "pending"
            existing.parse_error = None
            session.commit()
            enqueue_parse(existing.id)
        return existing, False

    key = raw_message_key(investigation_id, digest)
    put_raw_message(key, raw)

    row = ImportedMessage(
        investigation_id=investigation_id,
        connection_id=connection_id,
        provider_message_id=provider_message_id,
        internet_message_id=internet_message_id,
        sha256=digest,
        minio_key=key,
        folder=folder,
        received_at=received_at,
        parse_status="pending",
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        # A concurrent import of the same message won the unique constraint.
        session.rollback()
        existing = _find_existing(
            session,
            investigation_id=investigation_id,
            connection_id=connection_id,
            provider_message_id=provider_message_id,
            digest=digest,
        )
        if existing is None:
            raise
        return existing, False

    enqueue_parse(row.id)
    return row, True
