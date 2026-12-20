"""Business logic for runner-traffic; shared by gRPC and Celery entrypoints."""

from __future__ import annotations

from typing import Any


def analyze_traffic(
    investigation_id: str, filename: str, pcap: bytes
) -> dict[str, Any]:
    """Placeholder for offline PCAP analysis with TShark, Zeek or Suricata."""

    payload = pcap or b""
    return {
        "investigation_id": investigation_id,
        "filename": filename,
        "size_bytes": len(payload),
        "flows": [],
        "findings": [],
    }
