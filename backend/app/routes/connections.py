"""Mailbox connection, manual sync and import-job status endpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require_api_key
from app.crypto import encrypt_json
from app.db import get_db
from app.ingestion.errors import MailboxHostError
from app.ingestion.hosts import normalize_host, resolve_mailbox_address
from app.models import ImportJob, MailboxConnection
from app.validation import INVESTIGATION_ID_PATTERN

router = APIRouter(
    prefix="/api/v1",
    tags=["connections"],
    dependencies=[Depends(require_api_key)],
)


class SyncRequest(BaseModel):
    investigation_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=INVESTIGATION_ID_PATTERN,
    )


class MailboxCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024)

    @field_validator("username", "password")
    @classmethod
    def _no_control_characters(cls, value: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("must not contain control characters")
        return value


class _MailboxConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    security: Literal["ssl", "starttls"] = "ssl"
    batch_size: int = Field(default=50, ge=1, le=200)

    @field_validator("host")
    @classmethod
    def _normalize_host(cls, value: str) -> str:
        return normalize_host(value)


class ImapConfig(_MailboxConfig):
    mailbox: str = Field(default="INBOX", min_length=1, max_length=200)
    since: date | None = None

    @field_validator("mailbox")
    @classmethod
    def _valid_mailbox(cls, value: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("mailbox must not contain control characters")
        return value

    @model_validator(mode="after")
    def _default_port(self) -> ImapConfig:
        if self.port is None:
            self.port = 993 if self.security == "ssl" else 143
        return self


class Pop3Config(_MailboxConfig):
    @model_validator(mode="after")
    def _default_port(self) -> Pop3Config:
        if self.port is None:
            self.port = 995 if self.security == "ssl" else 110
        return self


class ConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["imap", "pop3"]
    display_name: str = Field(min_length=1, max_length=200)
    investigation_id: str = Field(
        min_length=1,
        max_length=64,
        pattern=INVESTIGATION_ID_PATTERN,
    )
    email_address: str | None = Field(default=None, max_length=320)
    config: ImapConfig | Pop3Config
    credentials: MailboxCredentials

    @model_validator(mode="before")
    @classmethod
    def _parse_provider_config(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        provider = data.get("provider")
        raw_config = data.get("config")
        if isinstance(raw_config, dict) and provider in {"imap", "pop3"}:
            model = ImapConfig if provider == "imap" else Pop3Config
            return {**data, "config": model.model_validate(raw_config)}
        return data

    @field_validator("display_name")
    @classmethod
    def _clean_display_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("display_name must not be blank")
        return value

    @field_validator("email_address")
    @classmethod
    def _clean_email_address(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        if "@" not in value or any(ch.isspace() or ord(ch) < 32 for ch in value):
            raise ValueError("email_address must be a plain email address")
        return value

    @model_validator(mode="after")
    def _config_matches_provider(self) -> ConnectionCreate:
        expected = ImapConfig if self.provider == "imap" else Pop3Config
        if not isinstance(self.config, expected):
            raise ValueError("config does not match the selected provider")  # noqa: TRY004
        return self


def _sync_mode(connection: MailboxConnection) -> str:
    return "incremental" if connection.cursor else "initial"


def _connection_payload(connection: MailboxConnection) -> dict:
    return {
        "id": connection.id,
        "provider": connection.provider,
        "display_name": connection.display_name,
        "email_address": connection.email_address,
        "investigation_id": connection.investigation_id,
        "config": connection.config or {},
        "status": connection.status,
        "last_synced_at": (
            connection.last_synced_at.isoformat()
            if connection.last_synced_at
            else None
        ),
        # Never include encrypted_secrets here.
        "created_at": (
            connection.created_at.isoformat() if connection.created_at else None
        ),
        "updated_at": (
            connection.updated_at.isoformat() if connection.updated_at else None
        ),
    }


def _job_payload(job: ImportJob) -> dict:
    return {
        "id": job.id,
        "connection_id": job.connection_id,
        "investigation_id": job.investigation_id,
        "mode": job.mode,
        "status": job.status,
        "imported_count": job.imported_count,
        "skipped_count": job.skipped_count,
        "error": job.error,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


@router.post("/connections", status_code=201)
def create_connection(
    payload: ConnectionCreate,
    db: Session = Depends(get_db),
) -> dict:
    """Create an IMAP or POP3 mailbox connection with encrypted credentials."""

    config = payload.config
    if config.port is None:  # pragma: no cover - model validator fills this
        raise HTTPException(status_code=500, detail="mailbox port is not configured")
    try:
        # Validate host syntax and SSRF policy now; connectors resolve and pin
        # the address again immediately before each network connection.
        resolve_mailbox_address(config.host, config.port)
    except MailboxHostError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    email_address = payload.email_address
    if email_address is None and "@" in payload.credentials.username:
        email_address = payload.credentials.username

    connection = MailboxConnection(
        provider=payload.provider,
        display_name=payload.display_name,
        email_address=email_address,
        investigation_id=payload.investigation_id,
        config=config.model_dump(mode="json"),
        encrypted_secrets=encrypt_json(
            {
                "username": payload.credentials.username,
                "password": payload.credentials.password,
            }
        ),
        cursor={},
        status="active",
    )
    db.add(connection)
    db.commit()
    db.refresh(connection)
    return _connection_payload(connection)


@router.get("/connections")
def list_connections(db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(
        select(MailboxConnection).order_by(MailboxConnection.created_at.desc())
    ).all()
    return [_connection_payload(row) for row in rows]


@router.get("/connections/{connection_id}")
def get_connection(connection_id: str, db: Session = Depends(get_db)) -> dict:
    connection = db.get(MailboxConnection, connection_id)
    if connection is None:
        raise HTTPException(status_code=404, detail="connection not found")
    return _connection_payload(connection)


@router.delete("/connections/{connection_id}")
def delete_connection(connection_id: str, db: Session = Depends(get_db)) -> dict:
    connection = db.get(MailboxConnection, connection_id)
    if connection is None:
        raise HTTPException(status_code=404, detail="connection not found")
    # Imported evidence rows are kept; their connection_id becomes NULL.
    db.delete(connection)
    db.commit()
    return {"deleted": True, "connection_id": connection_id}


@router.post("/connections/{connection_id}/sync", status_code=202)
def start_sync(
    connection_id: str,
    payload: SyncRequest | None = None,
    db: Session = Depends(get_db),
) -> dict:
    connection = db.get(MailboxConnection, connection_id)
    if connection is None:
        raise HTTPException(status_code=404, detail="connection not found")
    if connection.status == "needs_reauth":
        raise HTTPException(
            status_code=409,
            detail="mailbox authorization failed; reconnect it before syncing",
        )

    requested_investigation = payload.investigation_id if payload else None
    if (
        connection.investigation_id
        and requested_investigation
        and connection.investigation_id != requested_investigation
    ):
        raise HTTPException(
            status_code=400,
            detail="investigation_id does not match this mailbox connection",
        )
    investigation_id = requested_investigation or connection.investigation_id
    if not investigation_id:
        raise HTTPException(
            status_code=400,
            detail="investigation_id is required for an unassigned connection",
        )
    if not connection.investigation_id:
        connection.investigation_id = investigation_id

    mode = _sync_mode(connection)
    job = ImportJob(
        connection_id=connection.id,
        investigation_id=investigation_id,
        mode=mode,
        status="queued",
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    # Local import avoids a module cycle through the Celery task module.
    from app.worker import sync_connection as sync_connection_task

    try:
        sync_connection_task.delay(job.id)
    except Exception as exc:
        job.status = "failed"
        job.error = "Could not enqueue sync job"
        job.finished_at = datetime.now(UTC)
        db.commit()
        raise HTTPException(
            status_code=503, detail="could not enqueue sync job; try again shortly"
        ) from exc
    return _job_payload(job)


@router.get("/import-jobs/{job_id}")
def get_import_job(job_id: str, db: Session = Depends(get_db)) -> dict:
    job = db.get(ImportJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="import job not found")
    return _job_payload(job)
