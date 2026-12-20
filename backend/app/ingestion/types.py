"""Provider-neutral types shared by mailbox connectors and ingestion."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol


@dataclass(slots=True)
class FetchedMessage:
    provider_message_id: str | None
    raw: bytes
    internet_message_id: str | None = None
    folder: str | None = None
    received_at: datetime | None = None


class Connector(Protocol):
    """A connector yields batches of messages plus the cursor checkpoint."""

    def fetch_batches(
        self, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]: ...

    def close(self) -> None: ...
