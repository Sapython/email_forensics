"""Business logic for runner-network; shared by gRPC and Celery entrypoints."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def inspect_network(
    investigation_id: str,
    domains: Iterable[str] = (),
    urls: Iterable[str] = (),
    ip_addresses: Iterable[str] = (),
) -> dict[str, Any]:
    """Placeholder for DNS, RDAP, TLS and OSINT checks.

    Replace these placeholder observations with real adapters later. Keep
    this function free of gRPC and Celery types so both entrypoints can call
    it.
    """

    observations = []
    for kind, targets in (("domain", domains), ("url", urls), ("ip", ip_addresses)):
        for target in targets:
            observations.append(
                {
                    "kind": kind,
                    "target": target,
                    "detail": "not inspected yet",
                    "attributes": {},
                }
            )
    return {"investigation_id": investigation_id, "observations": observations}
