"""Business logic for analysis-worker; shared by gRPC and Celery entrypoints."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def analyze(
    investigation_id: str,
    artifact_uris: Iterable[str] = (),
    parameters: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Placeholder for embedding, graph and model-based analysis."""

    return {
        "investigation_id": investigation_id,
        "artifact_uris": list(artifact_uris),
        "parameters": dict(parameters or {}),
        "findings": [],
    }
