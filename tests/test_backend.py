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
