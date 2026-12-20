"""Business logic for scoring-worker; shared by gRPC and Celery entrypoints."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def score(
    investigation_id: str,
    findings: Iterable[Any] = (),
    network_observations: Iterable[Any] = (),
    attachment_findings: Iterable[Any] = (),
) -> dict[str, Any]:
    """Placeholder for configurable XGBoost/LightGBM/SHAP scoring rules."""

    return {
        "investigation_id": investigation_id,
        "score": 0.0,
        "severity": "unknown",
        "reasons": ["scoring model is not configured"],
    }
