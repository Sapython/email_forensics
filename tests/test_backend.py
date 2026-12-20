"""FastAPI boilerplate checks."""

from __future__ import annotations

from app.main import app
from fastapi.testclient import TestClient

client = TestClient(app)


def test_health() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "backend-api",
        "version": "0.1.0",
    }


def test_contract_endpoint_reads_proto_descriptor() -> None:
    response = client.get("/api/v1/contract")
    assert response.status_code == 200
    body = response.json()
    assert body["package"] == "email_forensics.v1"
    assert "EmailRunner" in body["services"]
    assert "ScoringWorker" in body["services"]


def test_mailbox_routes_require_api_key(monkeypatch) -> None:
    monkeypatch.delenv("API_KEY_FILE", raising=False)
    monkeypatch.setenv("API_KEY", "test-api-key")

    for path in (
        "/api/v1/connections",
        "/api/v1/oauth/gmail/authorize?investigation_id=inv-1",
    ):
        response = client.get(path)
        assert response.status_code == 401
        assert response.json()["detail"] == "invalid API key"


def test_mailbox_routes_fail_closed_without_api_key_configuration(monkeypatch) -> None:
    monkeypatch.delenv("API_KEY_FILE", raising=False)
    monkeypatch.delenv("API_KEY", raising=False)

    response = client.get("/api/v1/connections", headers={"X-API-Key": "anything"})
    assert response.status_code == 503
    assert response.json()["detail"] == "API key is not configured"
