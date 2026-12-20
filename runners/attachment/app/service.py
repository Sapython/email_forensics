"""Business logic for runner-attachment; shared by gRPC and Celery entrypoints."""

from __future__ import annotations

import hashlib
from typing import Any


def analyze_attachment(
    investigation_id: str,
    filename: str,
    content_type: str,
    content: bytes,
) -> dict[str, Any]:
    """Basic hashing and type detection; add YARA/ClamAV/oletools later."""

    payload = content or b""
    return {
        "investigation_id": investigation_id,
        "filename": filename,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "detected_type": content_type or "application/octet-stream",
        "size_bytes": len(payload),
        "findings": [],
    }
