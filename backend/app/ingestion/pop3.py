"""Read-only POP3 connector with UIDL-based checkpoints.

POP3 exposes one maildrop (no folders) and has no read/unread flags. This
connector never issues ``DELE``; messages remain on the server. UIDLs are kept
in the connection cursor so each sync only retrieves messages not yet imported.
"""

from __future__ import annotations

import logging
import poplib
import socket
import ssl
from collections.abc import Callable, Iterator
from typing import Any

from .errors import (
    MailboxAuthError,
    MailboxHostError,
    MailboxProtocolError,
    MailboxResolutionError,
    RetryableMailboxError,
)
from .hosts import mailbox_ssl_context, normalize_host, resolve_mailbox_address
from .types import FetchedMessage

logger = logging.getLogger(__name__)


def _open_pinned_socket(
    resolved_ip: str, port: int, timeout: float | None
) -> socket.socket:
    if timeout is not None and not timeout:
        raise ValueError("Non-blocking socket (timeout=0) is not supported")
    return socket.create_connection((resolved_ip, port), timeout)


class _PinnedPOP3(poplib.POP3):
    """POP3 that connects to a pre-validated IP while keeping the hostname."""

    def __init__(
        self, host: str, port: int, *, resolved_ip: str, timeout: float | None
    ) -> None:
        self._resolved_ip = resolved_ip
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        return _open_pinned_socket(self._resolved_ip, self.port, timeout)


class _PinnedPOP3SSL(poplib.POP3_SSL):
    """Implicit-TLS POP3 pinned to an IP with hostname/SNI verification."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        resolved_ip: str,
        context: ssl.SSLContext,
        timeout: float | None,
    ) -> None:
        self._resolved_ip = resolved_ip
        super().__init__(host, port, timeout=timeout, context=context)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        sock = _open_pinned_socket(self._resolved_ip, self.port, timeout)
        return self.context.wrap_socket(sock, server_hostname=self.host)


def _close_quietly(client: Any) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except (poplib.error_proto, OSError, ssl.SSLError):
            logger.debug("POP3 cleanup after failure also failed", exc_info=True)


def _parse_uidl_lines(lines: Any) -> list[tuple[int, str]]:
    entries: list[tuple[int, str]] = []
    seen: set[str] = set()
    for line in lines or []:
        if not isinstance(line, bytes):
            raise MailboxProtocolError("POP3 server returned a non-bytes UIDL line")
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise MailboxProtocolError("POP3 server returned a malformed UIDL line")
        try:
            message_number = int(parts[0])
            unique_id = parts[1].decode("ascii")
        except (ValueError, UnicodeDecodeError) as exc:
            raise MailboxProtocolError("POP3 server returned an invalid UIDL") from exc
        if message_number < 1 or not unique_id or len(unique_id) > 500:
            raise MailboxProtocolError("POP3 server returned an invalid UIDL")
        if unique_id in seen:
            raise MailboxProtocolError("POP3 server returned a duplicate UIDL")
        seen.add(unique_id)
        entries.append((message_number, unique_id))
    return entries


def _reconstruct_message(lines: Any) -> bytes:
    # poplib strips CRLF and dot-stuffing; POP3 transmits canonical CRLF lines.
    raw_lines = [line for line in (lines or []) if isinstance(line, bytes)]
    if not raw_lines:
        return b""
    return b"\r\n".join(raw_lines) + b"\r\n"


class Pop3Connector:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        security: str = "ssl",
        timeout: float = 30.0,
        batch_size: int = 50,
        resolved_ip: str | None = None,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        if security not in {"ssl", "starttls"}:
            raise ValueError("POP3 security must be 'ssl' or 'starttls'")
        if not 1 <= int(port) <= 65535:
            raise ValueError("POP3 port must be between 1 and 65535")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self.host = normalize_host(host)
        self.port = int(port)
        self.username = username
        self.password = password
        self.security = security
        self.timeout = timeout
        self.batch_size = batch_size
        self._resolved_ip = resolved_ip
        self._client_factory = client_factory

    def close(self) -> None:
        # Connections are opened and closed inside fetch_batches().
        return None

    def _new_client(self) -> Any:
        if self._client_factory is not None:
            client = self._client_factory()
        else:
            resolved_ip = self._resolved_ip or resolve_mailbox_address(
                self.host, self.port
            )
            context = mailbox_ssl_context()
            if self.security == "ssl":
                client = _PinnedPOP3SSL(
                    self.host,
                    self.port,
                    resolved_ip=resolved_ip,
                    context=context,
                    timeout=self.timeout,
                )
            else:
                client = _PinnedPOP3(
                    self.host,
                    self.port,
                    resolved_ip=resolved_ip,
                    timeout=self.timeout,
                )

        if self.security == "starttls":
            try:
                client.stls(context=mailbox_ssl_context())
            except poplib.error_proto as exc:
                raise MailboxProtocolError("POP3 server refused STARTTLS") from exc
        return client

    def _connect(self) -> Any:
        client: Any = None
        try:
            client = self._new_client()
            try:
                client.user(self.username)
                client.pass_(self.password)
            except poplib.error_proto as exc:
                raise MailboxAuthError(
                    "POP3 authentication failed; check the username and password/app password"
                ) from exc
            return client
        except (
            MailboxAuthError,
            MailboxProtocolError,
            RetryableMailboxError,
            MailboxHostError,
            MailboxResolutionError,
        ):
            _close_quietly(client)
            raise
        except ssl.SSLCertVerificationError as exc:
            _close_quietly(client)
            raise MailboxProtocolError("POP3 TLS certificate verification failed") from exc
        except ssl.SSLError as exc:
            _close_quietly(client)
            raise RetryableMailboxError("POP3 TLS handshake failed") from exc
        except poplib.error_proto as exc:
            _close_quietly(client)
            raise RetryableMailboxError("POP3 server rejected the connection") from exc
        except OSError as exc:
            _close_quietly(client)
            raise RetryableMailboxError("Could not connect to POP3 server") from exc

    def fetch_batches(
        self, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        client = self._connect()
        try:
            yield from self._fetch_batches(client, cursor)
        except (MailboxAuthError, MailboxProtocolError, RetryableMailboxError):
            raise
        except ssl.SSLError as exc:
            raise RetryableMailboxError("POP3 TLS connection failed") from exc
        except poplib.error_proto as exc:
            raise RetryableMailboxError("POP3 connection failed") from exc
        except OSError as exc:
            raise RetryableMailboxError("POP3 connection failed") from exc
        finally:
            try:
                client.quit()
            except (poplib.error_proto, OSError, ssl.SSLError):
                _close_quietly(client)

    def _fetch_batches(
        self, client: Any, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        try:
            _resp, uidl_lines, _octets = client.uidl()
        except poplib.error_proto as exc:
            raise MailboxProtocolError(
                "POP3 UIDL failed; the server must support UIDL for safe incremental import"
            ) from exc
        entries = _parse_uidl_lines(uidl_lines)

        seen: list[str] = []
        seen_set: set[str] = set()
        raw_seen = cursor.get("uidls", [])
        if isinstance(raw_seen, list):
            for item in raw_seen:
                if isinstance(item, str) and item and item not in seen_set:
                    seen.append(item)
                    seen_set.add(item)

        new_entries = [(num, uid) for num, uid in entries if uid not in seen_set]
        if not new_entries:
            yield [], {"uidls": list(seen)}
            return

        for start in range(0, len(new_entries), self.batch_size):
            batch = new_entries[start : start + self.batch_size]
            messages: list[FetchedMessage] = []
            for message_number, unique_id in batch:
                try:
                    _resp, lines, _octets = client.retr(message_number)
                except poplib.error_proto as exc:
                    raise RetryableMailboxError(
                        "POP3 server could not retrieve a message"
                    ) from exc
                raw = _reconstruct_message(lines)
                if not raw:
                    logger.warning(
                        "POP3 message %s returned empty content; skipping", message_number
                    )
                else:
                    messages.append(
                        FetchedMessage(
                            provider_message_id=f"pop3:{unique_id}",
                            raw=raw,
                            folder="INBOX",
                        )
                    )
                if unique_id not in seen_set:
                    seen.append(unique_id)
                    seen_set.add(unique_id)

            # Cursor only includes messages whose retrieval was handled in this
            # batch; a crash refetches the uncommitted batch and dedupe absorbs it.
            yield messages, {"uidls": list(seen)}
