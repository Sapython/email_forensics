"""Celery tasks for runner-network."""

from __future__ import annotations

from typing import Any

from email_forensics_kit import create_celery_app

from app.service import inspect_network

celery_app = create_celery_app("runner-network", default_queue="runner_network")


@celery_app.task(name="runner_network.inspect_network")
def inspect_network_task(
    investigation_id: str,
    domains: list[str] | None = None,
    urls: list[str] | None = None,
    ip_addresses: list[str] | None = None,
) -> dict[str, Any]:
    result = inspect_network(
        investigation_id, domains or [], urls or [], ip_addresses or []
    )
    return {"ok": True, **result}
