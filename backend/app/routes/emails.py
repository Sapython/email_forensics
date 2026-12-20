"""Raw .eml upload and imported-message listing endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Path, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require_api_key
from app.db import get_db
from app.ingestion.service import ingest_raw_message
from app.models import ImportedMessage
from app.validation import INVESTIGATION_ID_PATTERN

router = APIRouter(
    prefix="/api/v1",
    tags=["emails"],
    dependencies=[Depends(require_api_key)],
)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB

InvestigationId = Annotated[
    str,
    Path(min_length=1, max_length=64, pattern=INVESTIGATION_ID_PATTERN),
]


def _email_payload(row: ImportedMessage) -> dict:
    return {
        "id": row.id,
        "connection_id": row.connection_id,
        "investigation_id": row.investigation_id,
        "provider_message_id": row.provider_message_id,
        "internet_message_id": row.internet_message_id,
        "sha256": row.sha256,
        "subject": row.subject,
        "from_address": row.from_address,
        "folder": row.folder,
        "received_at": row.received_at.isoformat() if row.received_at else None,
        "parse_status": row.parse_status,
        "parse_error": row.parse_error,
        "minio_key": row.minio_key,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.post("/investigations/{investigation_id}/emails", status_code=202)
async def upload_email(
    investigation_id: InvestigationId,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict:
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    await file.close()
    if not raw:
        raise HTTPException(status_code=400, detail="empty file")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file too large")
    try:
        row, created = ingest_raw_message(
            db,
            investigation_id=investigation_id,
            raw=raw,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "id": row.id,
        "created": created,
        "sha256": row.sha256,
        "parse_status": row.parse_status,
    }


@router.get("/investigations/{investigation_id}/emails")
def list_emails(
    investigation_id: InvestigationId,
    db: Session = Depends(get_db),
) -> list[dict]:
    rows = db.scalars(
        select(ImportedMessage)
        .where(ImportedMessage.investigation_id == investigation_id)
        .order_by(ImportedMessage.created_at.desc())
    ).all()
    return [_email_payload(row) for row in rows]
