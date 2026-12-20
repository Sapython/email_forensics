"""Celery tasks for runner-traffic."""

from __future__ import annotations

import base64
from typing import Any

from email_forensics_kit import create_celery_app

from app.service import analyze_traffic

celery_app = create_celery_app("runner-traffic", default_queue="runner_traffic")


@celery_app.task(name="runner_traffic.analyze_traffic")
def analyze_traffic_task(
    investigation_id: str, filename: str, pcap_b64: str
) -> dict[str, Any]:
    pcap = base64.b64decode(pcap_b64.encode("ascii"))
    result = analyze_traffic(investigation_id, filename, pcap)
    return {"ok": True, **result}
