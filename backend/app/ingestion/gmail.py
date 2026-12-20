"""Read-only Gmail API connector.

Only raw RFC 822 bytes and stable Gmail message IDs leave this module. The
connector never parses bodies and never modifies labels or read state.

Cursor checkpoints are deliberately conservative:

* During an initial sync the cursor stays ``{}`` until every listed message has
  been fetched and yielded. If the worker dies mid-way, the next sync repeats
  the listing and dedupe absorbs already-imported messages.
* During an incremental sync the cursor stays at the previous ``history_id``
  until every history page has been processed, then advances to the latest
  history ID returned by Gmail.

Checkpointing a newer history ID while pages remain would permanently skip mail
that arrived during a long import.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Iterator
from typing import Any, Self
from urllib.parse import quote

import httpx

from .errors import MailboxAuthError
from .types import FetchedMessage

logger = logging.getLogger(__name__)

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
_RATE_LIMIT_REASONS = {
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "quotaExceeded",
    "backendError",
}


class GmailAuthError(MailboxAuthError):
    """The access token is missing a required scope or is no longer valid."""


def decode_gmail_raw(encoded: str) -> bytes:
    """Decode Gmail's base64url ``raw`` payload (padding is optional)."""

    padded = encoded + "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _error_reason(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        errors = error.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            reason = errors[0].get("reason")
            return str(reason) if reason else None
        status = error.get("status")
        return str(status) if status else None
    return None


class GmailConnector:
    def __init__(
        self,
        access_token: str,
        *,
        client: httpx.Client | None = None,
        batch_size: int = 20,
        page_size: int = 100,
        label_id: str = "INBOX",
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self._headers = {"Authorization": f"Bearer {access_token}"}
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=30.0)
        self.batch_size = batch_size
        self.page_size = page_size
        self.label_id = label_id

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _request(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> httpx.Response:
        response = self.client.get(
            f"{GMAIL_API_BASE}{path}", params=params, headers=self._headers
        )
        if response.status_code == 401:
            raise GmailAuthError("Gmail access token was rejected; reconnect the mailbox")
        if response.status_code == 403 and _error_reason(response) not in _RATE_LIMIT_REASONS:
            raise GmailAuthError("Gmail access was denied; reconnect the mailbox")
        response.raise_for_status()
        return response

    def profile(self) -> dict[str, Any]:
        return self._request("/profile").json()

    def fetch_batches(
        self, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        history_id = cursor.get("history_id")
        if not history_id:
            yield from self._initial_sync()
            return
        yield from self._incremental_sync(str(history_id))

    def _fetch_message(
        self, message_id: str, *, folder: str
    ) -> FetchedMessage | None:
        encoded_id = quote(message_id, safe="")
        try:
            response = self._request(
                f"/messages/{encoded_id}", params={"format": "raw"}
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                # A message listed in history may have been permanently deleted
                # before we fetched it. Skip it instead of wedging every sync.
                logger.warning("Gmail message %s no longer exists; skipping", message_id)
                return None
            raise
        data = response.json()
        raw = data.get("raw")
        if not isinstance(raw, str):
            raise TypeError(f"Gmail message {message_id!r} did not include raw MIME")
        return FetchedMessage(
            provider_message_id=message_id,
            raw=decode_gmail_raw(raw),
            folder=folder,
        )

    def _initial_sync(self) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        profile = self.profile()
        history_id = profile.get("historyId")
        if history_id is None:
            raise RuntimeError("Gmail profile response did not include historyId")
        history_id = str(history_id)

        page_token: str | None = None
        batch: list[FetchedMessage] = []

        while True:
            params: dict[str, Any] = {
                "labelIds": self.label_id,
                "maxResults": self.page_size,
            }
            if page_token:
                params["pageToken"] = page_token
            body = self._request("/messages", params=params).json()

            for item in body.get("messages", []):
                fetched = self._fetch_message(item["id"], folder=self.label_id)
                if fetched is None:
                    continue
                batch.append(fetched)
                if len(batch) >= self.batch_size:
                    # Initial sync is not complete yet: keep the cursor empty so
                    # a crash restarts the listing instead of skipping messages.
                    yield batch, {}
                    batch = []

            page_token = body.get("nextPageToken")
            if not page_token:
                break

        # Always emit a final checkpoint, even when the last batch was empty.
        yield batch, {"history_id": history_id}

    def _incremental_sync(
        self, start_history_id: str
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        page_token: str | None = None
        latest_history_id = start_history_id
        seen: set[str] = set()
        batch: list[FetchedMessage] = []

        while True:
            params: dict[str, Any] = {
                "startHistoryId": start_history_id,
                "historyTypes": "messageAdded",
                "labelId": self.label_id,
                "maxResults": self.page_size,
            }
            if page_token:
                params["pageToken"] = page_token
            try:
                body = self._request("/history", params=params).json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    # History too old/expired: resync from scratch. Dedupe
                    # absorbs messages that were already imported.
                    yield from self._initial_sync()
                    return
                raise

            latest_history_id = str(body.get("historyId", latest_history_id))
            for record in body.get("history", []):
                for added in record.get("messagesAdded", []):
                    message = added["message"]
                    message_id = message["id"]
                    if message_id in seen:
                        continue
                    seen.add(message_id)
                    fetched = self._fetch_message(message_id, folder=self.label_id)
                    if fetched is None:
                        continue
                    batch.append(fetched)
                    if len(batch) >= self.batch_size:
                        # More history pages may remain; keep the old start ID.
                        yield batch, {"history_id": start_history_id}
                        batch = []

            page_token = body.get("nextPageToken")
            if not page_token:
                break

        yield batch, {"history_id": latest_history_id}
