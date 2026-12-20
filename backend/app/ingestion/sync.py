"""Mailbox sync orchestration: token refresh, locking, batching, checkpoints."""

from __future__ import annotations

import logging
import secrets
import time
from datetime import UTC, date, datetime
from typing import Any

import httpx
import redis
from email_forensics_kit import ConfigError, redis_url
from sqlalchemy.orm import Session

from app.crypto import decrypt_json, encrypt_json
from app.db import SessionLocal
from app.ingestion.errors import (
    MailboxAuthError,
    MailboxHostError,
    MailboxProtocolError,
    MailboxResolutionError,
    RetryableMailboxError,
)
from app.ingestion.gmail import GmailConnector
from app.ingestion.imap import ImapConnector
from app.ingestion.oauth import get_provider, tokens_for_storage
from app.ingestion.pop3 import Pop3Connector
from app.ingestion.service import ingest_raw_message
from app.ingestion.types import Connector, FetchedMessage
from app.models import ImportJob, MailboxConnection

logger = logging.getLogger(__name__)

SYNC_LOCK_TTL_SECONDS = 1800
_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
_REFRESH_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""


class NeedsReauthError(RuntimeError):
    """Stored OAuth grant is missing, revoked or expired and must be reconnected."""


class RetryableSyncError(RuntimeError):
    """Transient failure; the Celery task should retry after a backoff."""


def _now() -> datetime:
    return datetime.now(UTC)


def _redis_client() -> redis.Redis:
    # DB 0 holds application state; Celery's result backend uses DB 1.
    return redis.Redis.from_url(redis_url(db=0), decode_responses=True)


class SyncLock:
    """Per-connection Redis lock with safe owner-checked release/refresh."""

    def __init__(
        self,
        connection_id: str,
        *,
        client: redis.Redis | None = None,
        ttl: int = SYNC_LOCK_TTL_SECONDS,
    ) -> None:
        self.connection_id = connection_id
        self.key = f"lock:sync:{connection_id}"
        self.ttl = ttl
        self.token = secrets.token_urlsafe(32)
        self._owns_client = client is None
        self._client = client or _redis_client()

    def acquire(self) -> bool:
        return bool(self._client.set(self.key, self.token, nx=True, ex=self.ttl))

    def refresh(self) -> bool:
        result = self._client.eval(_REFRESH_LOCK_SCRIPT, 1, self.key, self.token, self.ttl)
        return bool(int(result or 0))

    def release(self) -> None:
        try:
            self._client.eval(_RELEASE_LOCK_SCRIPT, 1, self.key, self.token)
        except redis.RedisError:
            logger.warning("could not release sync lock %s", self.key, exc_info=True)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


def _safe_rollback(session: Session) -> None:
    try:
        session.rollback()
    except Exception:
        logger.warning("database rollback failed", exc_info=True)


def _finish_failed(session: Session, job_id: str, message: str) -> None:
    _safe_rollback(session)
    job = session.get(ImportJob, job_id)
    if job is None or job.status == "succeeded":
        return
    job.status = "failed"
    job.error = message[:1000]
    job.finished_at = _now()
    try:
        session.commit()
    except Exception:
        logger.exception("could not persist failure for import job %s", job_id)
        _safe_rollback(session)


def mark_job_failed(job_id: str, message: str) -> None:
    """Mark a job failed from the Celery task after retries are exhausted."""

    with SessionLocal() as session:
        _finish_failed(session, job_id, message)


def _mark_needs_reauth(
    session: Session, job_id: str, connection_id: str | None, message: str
) -> None:
    _safe_rollback(session)
    job = session.get(ImportJob, job_id)
    connection = (
        session.get(MailboxConnection, connection_id) if connection_id else None
    )
    if connection is not None:
        connection.status = "needs_reauth"
    if job is not None and job.status != "succeeded":
        job.status = "failed"
        job.error = message
        job.finished_at = _now()
    try:
        session.commit()
    except Exception:
        logger.exception("could not persist needs_reauth for job %s", job_id)
        _safe_rollback(session)


def _mark_retryable(session: Session, job_id: str, message: str) -> None:
    _safe_rollback(session)
    job = session.get(ImportJob, job_id)
    if job is None or job.status in {"succeeded", "failed"}:
        return
    job.status = "queued"
    job.error = message[:1000]
    job.finished_at = None
    try:
        session.commit()
    except Exception:
        logger.exception("could not persist retry state for job %s", job_id)
        _safe_rollback(session)


def ensure_access_token(session: Session, connection: MailboxConnection) -> str:
    """Return a usable Gmail access token, refreshing and persisting if needed."""

    if connection.status == "needs_reauth":
        raise NeedsReauthError(
            "Gmail authorization expired or was revoked; reconnect the mailbox."
        )
    if connection.provider != "gmail":
        raise ConfigError(f"unsupported mailbox provider {connection.provider!r}")

    secrets = decrypt_json(connection.encrypted_secrets)
    if not secrets:
        raise NeedsReauthError("Mailbox has no stored authorization; reconnect it.")

    expires_at = float(secrets.get("expires_at") or 0)
    if secrets.get("access_token") and expires_at > time.time() + 300:
        return str(secrets["access_token"])

    refresh_token = secrets.get("refresh_token")
    if not refresh_token:
        raise NeedsReauthError(
            "Gmail connection has no refresh token; reconnect the mailbox."
        )

    provider = get_provider("gmail")
    if provider is None:  # pragma: no cover - provider is static
        raise ConfigError("Gmail OAuth provider is not configured")
    try:
        refreshed = provider.refresh(refresh_token=str(refresh_token))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (400, 401, 403):
            connection.status = "needs_reauth"
            session.commit()
            raise NeedsReauthError(
                "Gmail authorization expired or was revoked; reconnect the mailbox."
            ) from exc
        raise

    stored = tokens_for_storage({**secrets, **refreshed})
    if refreshed.get("refresh_token"):
        stored["refresh_token"] = str(refreshed["refresh_token"])
    elif refresh_token:
        # Google normally keeps the same refresh token; preserve it if omitted.
        stored["refresh_token"] = str(refresh_token)
    connection.encrypted_secrets = encrypt_json(stored)
    connection.status = "active"
    session.commit()
    return str(stored["access_token"])


def build_connector(
    session: Session, connection: MailboxConnection
) -> Connector:
    """Build the connector and credentials for a stored mailbox connection."""

    if connection.provider == "gmail":
        return GmailConnector(ensure_access_token(session, connection))

    secrets = decrypt_json(connection.encrypted_secrets)
    username = secrets.get("username") if isinstance(secrets, dict) else None
    password = secrets.get("password") if isinstance(secrets, dict) else None
    if not isinstance(username, str) or not isinstance(password, str):
        raise ConfigError("Mailbox credentials are incomplete; reconnect the mailbox")

    config = connection.config if isinstance(connection.config, dict) else {}
    try:
        host = str(config["host"])
        port = int(config["port"])
        security = str(config.get("security", "ssl"))
        batch_size = int(config.get("batch_size", 50))
        if connection.provider == "imap":
            since_raw = config.get("since")
            since = (
                date.fromisoformat(since_raw)
                if isinstance(since_raw, str) and since_raw
                else None
            )
            return ImapConnector(
                host=host,
                port=port,
                security=security,
                username=username,
                password=password,
                mailbox=str(config.get("mailbox") or "INBOX"),
                since=since,
                batch_size=batch_size,
            )
        if connection.provider == "pop3":
            return Pop3Connector(
                host=host,
                port=port,
                security=security,
                username=username,
                password=password,
                batch_size=batch_size,
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError("Mailbox connection configuration is invalid") from exc
    raise ConfigError(f"unsupported mailbox provider {connection.provider!r}")


def process_batch(
    session: Session,
    *,
    connection: MailboxConnection,
    job: ImportJob,
    investigation_id: str,
    batch: list[FetchedMessage],
    cursor: dict[str, Any],
    stats: dict[str, int],
) -> None:
    """Ingest one batch, then persist the cursor and job counters together."""

    for fetched in batch:
        _row, created = ingest_raw_message(
            session,
            investigation_id=investigation_id,
            raw=fetched.raw,
            connection_id=connection.id,
            provider_message_id=fetched.provider_message_id,
            internet_message_id=fetched.internet_message_id,
            folder=fetched.folder,
            received_at=fetched.received_at,
        )
        stats["imported" if created else "skipped"] += 1

    connection.cursor = dict(cursor)
    job.imported_count = stats["imported"]
    job.skipped_count = stats["skipped"]
    session.commit()


def run_sync_job(job_id: str) -> None:
    """Execute one queued/retried import job. Raises RetryableSyncError to retry."""

    logger.info("sync job %s starting", job_id)
    session = SessionLocal()
    lock: SyncLock | None = None
    lock_acquired = False
    connector: Connector | None = None
    connection_id: str | None = None

    try:
        # Dispatch holds this row lock until the broker has accepted the job.
        job = session.get(ImportJob, job_id, with_for_update=True)
        if job is None:
            logger.warning("sync job %s no longer exists", job_id)
            return
        if job.status != "queued":
            return

        connection_id = job.connection_id
        if connection_id is None:
            _finish_failed(session, job_id, "Import job has no mailbox connection")
            return

        job.status = "running"
        job.started_at = _now()
        job.finished_at = None
        job.error = None
        session.commit()

        try:
            lock = SyncLock(connection_id)
            lock_acquired = lock.acquire()
        except redis.RedisError as exc:
            raise RetryableSyncError("Redis is unavailable while acquiring sync lock") from exc

        if not lock_acquired:
            job = session.get(ImportJob, job_id)
            if job is not None:
                job.status = "skipped"
                job.error = "A sync is already running for this mailbox"
                job.finished_at = _now()
                session.commit()
            logger.info("sync job %s skipped; sync already running for %s", job_id, connection_id)
            return

        # Re-read after acquiring the lock in case another worker just rotated tokens.
        session.expire_all()
        job = session.get(ImportJob, job_id)
        connection = session.get(MailboxConnection, connection_id)
        if job is None or connection is None:
            _finish_failed(session, job_id, "Mailbox connection no longer exists")
            return

        investigation_id = job.investigation_id
        if not connection.investigation_id:
            connection.investigation_id = investigation_id
            session.commit()

        connector = build_connector(session, connection)
        cursor = dict(connection.cursor or {})
        # Preserve counters from earlier batches when Celery retries this job.
        stats = {
            "imported": int(job.imported_count or 0),
            "skipped": int(job.skipped_count or 0),
        }

        for batch, new_cursor in connector.fetch_batches(cursor):
            process_batch(
                session,
                connection=connection,
                job=job,
                investigation_id=investigation_id,
                batch=batch,
                cursor=new_cursor,
                stats=stats,
            )
            try:
                lock_refreshed = lock.refresh()
            except redis.RedisError as exc:
                raise RetryableSyncError(
                    "Redis is unavailable while refreshing sync lock"
                ) from exc
            if not lock_refreshed:
                raise RetryableSyncError("Sync lock expired while importing")

        connection.last_synced_at = _now()
        connection.status = "active"
        job.status = "succeeded"
        job.error = None
        job.finished_at = _now()
        job.imported_count = stats["imported"]
        job.skipped_count = stats["skipped"]
        session.commit()
        logger.info(
            "sync job %s finished for connection %s: imported=%s skipped=%s",
            job_id,
            connection_id,
            stats["imported"],
            stats["skipped"],
        )
    except NeedsReauthError as exc:
        _mark_needs_reauth(session, job_id, connection_id, str(exc))
        logger.warning("sync job %s needs reauthorization: %s", job_id, exc)
    except MailboxAuthError as exc:
        message = str(exc) or "Mailbox authentication was rejected; reconnect the mailbox."
        _mark_needs_reauth(session, job_id, connection_id, message)
        logger.warning("sync job %s mailbox authentication failed: %s", job_id, message)
    except RetryableSyncError as exc:
        _mark_retryable(session, job_id, str(exc))
        raise
    except RetryableMailboxError as exc:
        message = str(exc) or "Mailbox server connection failed"
        _mark_retryable(session, job_id, message)
        raise RetryableSyncError(message) from exc
    except MailboxResolutionError as exc:
        message = str(exc) or "Could not resolve mailbox host"
        _mark_retryable(session, job_id, message)
        raise RetryableSyncError(message) from exc
    except MailboxHostError as exc:
        message = str(exc) or "Mailbox host is not allowed"
        _finish_failed(session, job_id, message)
        logger.warning("sync job %s mailbox host rejected: %s", job_id, message)
    except MailboxProtocolError as exc:
        message = str(exc) or "Mailbox server rejected a command"
        _finish_failed(session, job_id, message)
        logger.warning("sync job %s mailbox protocol error: %s", job_id, message)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 429 or status >= 500:
            message = f"Gmail API returned transient HTTP {status}"
            _mark_retryable(session, job_id, message)
            raise RetryableSyncError(message) from exc
        message = f"Gmail API returned HTTP {status}"
        _finish_failed(session, job_id, message)
        logger.warning("sync job %s failed: %s", job_id, message)
    except httpx.HTTPError as exc:
        message = "Could not reach Gmail API"
        _mark_retryable(session, job_id, message)
        raise RetryableSyncError(message) from exc
    except redis.RedisError as exc:
        message = "Redis is unavailable during sync"
        _mark_retryable(session, job_id, message)
        raise RetryableSyncError(message) from exc
    except ConfigError as exc:
        _finish_failed(session, job_id, str(exc))
        logger.warning("sync job %s configuration error: %s", job_id, exc)
    except Exception as exc:  # convert unknown failures to job state
        message = f"Import failed due to an internal error ({type(exc).__name__})"
        _finish_failed(session, job_id, message)
        logger.exception("sync job %s failed unexpectedly", job_id)
    finally:
        if connector is not None:
            connector.close()
        if lock is not None:
            if lock_acquired:
                lock.release()
            lock.close()
        session.close()
