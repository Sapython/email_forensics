"""Regression coverage for immediate Gmail import and delayed follow-up."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, Mock

import pytest
from app import worker
from app.models import Base, ImportJob, MailboxConnection
from app.routes import connections, oauth
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import JSON, create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'mailbox.db'}")
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, JSONB):
                monkeypatch.setattr(column, "type", column.type.with_variant(JSON(), "sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "SessionLocal", factory)
    yield factory
    engine.dispose()


@pytest.mark.parametrize("broker_up", [True, False])
def test_gmail_callback_creates_and_dispatches_initial_job(
    sessions, monkeypatch, broker_up
):
    provider = Mock()
    provider.name = "gmail"
    provider.exchange_code.return_value = {"access_token": "test-token", "expires_in": 3600}
    monkeypatch.setattr(oauth, "get_provider", lambda _: provider)
    monkeypatch.setattr(
        oauth,
        "pop_oauth_state",
        lambda _: {
            "provider": "gmail",
            "investigation_id": "case-1",
            "display_name": "Test mailbox",
            "redirect_uri": "https://example.test/api/v1/oauth/gmail/callback",
            "code_verifier": "test-verifier",
        },
    )
    connector = MagicMock()
    connector.__enter__.return_value = connector
    connector.profile.return_value = {"emailAddress": "analyst@example.test"}
    monkeypatch.setattr(oauth, "GmailConnector", lambda _: connector)
    monkeypatch.delenv("TOKEN_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "test-key")
    published = Mock(side_effect=None if broker_up else OSError("broker unavailable"))
    monkeypatch.setattr(worker.sync_connection, "delay", published)

    def get_db():
        with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(oauth.router)
    app.dependency_overrides[oauth.get_db] = get_db
    with TestClient(app) as client:
        result = client.get(
            "/api/v1/oauth/gmail/callback",
            params={"code": "test-code", "state": "test-state"},
        )
    assert result.status_code == 200
    response = result.json()
    job_id = response["import_job_id"]
    published.assert_called_once_with(job_id)
    with sessions() as session:
        job = session.get(ImportJob, job_id)
        assert job.mode == "initial"
        assert job.connection_id == response["connection_id"]
        assert job.status == ("queued" if broker_up else "pending_dispatch")

    published.side_effect = None
    published.reset_mock()
    assert worker.sync_all_connections() == (0 if broker_up else 1)
    if not broker_up:
        published.assert_called_once_with(job_id)
    with sessions() as session:
        assert connections.start_sync(response["connection_id"], db=session)["id"] == job_id


def test_scheduled_sync_waits_at_least_fifteen_minutes_after_completion(
    sessions, monkeypatch
):
    published = Mock()
    monkeypatch.setattr(worker.sync_connection, "delay", published)
    with sessions.begin() as session:
        connection = MailboxConnection(
            provider="gmail",
            display_name="Test mailbox",
            investigation_id="case-1",
            encrypted_secrets="unused",
            cursor={"history_id": "last-read"},
            last_synced_at=datetime.now(UTC) - timedelta(minutes=14),
        )
        session.add(connection)
        session.flush()
        job = worker.create_sync_job(session, connection, "case-1")
        job.status = "succeeded"
        job.finished_at = connection.last_synced_at
    assert worker.sync_all_connections() == 0
    published.assert_not_called()

    with sessions.begin() as session:
        connection = session.get(MailboxConnection, connection.id)
        job = session.get(ImportJob, job.id)
        job.finished_at = connection.last_synced_at = datetime.now(UTC) - timedelta(minutes=16)
    assert worker.sync_all_connections() == 1
    assert worker.sync_all_connections() == 0
    with sessions() as session:
        next_job = session.scalar(select(ImportJob).where(ImportJob.status == "queued"))
        assert next_job.mode == "incremental"
        published.assert_called_once_with(next_job.id)
