"""Read-only IMAP connector with UIDVALIDITY-aware checkpoints.

The connector authenticates with a password/app password over TLS, opens the
mailbox with EXAMINE (``select(..., readonly=True)``), and fetches raw bytes
with ``UID FETCH ... (UID BODY.PEEK[])`` so importing never sets ``\\Seen``.
"""

from __future__ import annotations

import imaplib
import logging
import re
import socket
import ssl
from collections.abc import Callable, Iterator
from datetime import date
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

_UID_META_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def format_imap_date(value: date) -> str:
    """Format a date for IMAP SINCE (locale-independent)."""

    return f"{value.day:02d}-{_MONTHS[value.month - 1]}-{value.year:04d}"


def _open_pinned_socket(
    resolved_ip: str, port: int, timeout: float | None
) -> socket.socket:
    if timeout is not None and not timeout:
        raise ValueError("Non-blocking socket (timeout=0) is not supported")
    return socket.create_connection((resolved_ip, port), timeout)


class _PinnedIMAP4(imaplib.IMAP4):
    """IMAP4 that connects to a pre-validated IP while keeping the hostname."""

    def __init__(
        self, host: str, port: int, *, resolved_ip: str, timeout: float | None
    ) -> None:
        self._resolved_ip = resolved_ip
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        return _open_pinned_socket(self._resolved_ip, self.port, timeout)


class _PinnedIMAP4SSL(imaplib.IMAP4_SSL):
    """Implicit-TLS IMAP4 pinned to an IP with hostname/SNI verification."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        resolved_ip: str,
        ssl_context: ssl.SSLContext,
        timeout: float | None,
    ) -> None:
        self._resolved_ip = resolved_ip
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        sock = _open_pinned_socket(self._resolved_ip, self.port, timeout)
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


def _parse_search_uids(data: Any) -> set[int]:
    uids: set[int] = set()
    for part in data or []:
        if isinstance(part, bytes):
            for token in part.split():
                if token.isdigit():
                    uids.add(int(token))
    return uids


def _parse_fetch_response(data: Any) -> dict[int, bytes]:
    messages: dict[int, bytes] = {}
    for item in data or []:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta, raw = item[0], item[1]
        if not isinstance(meta, bytes) or not isinstance(raw, bytes):
            continue
        match = _UID_META_RE.search(meta)
        if match is not None:
            messages[int(match.group(1))] = raw
    return messages


def _shutdown_quietly(client: Any) -> None:
    shutdown = getattr(client, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown()
        except (imaplib.IMAP4.error, OSError, ssl.SSLError):
            logger.debug("IMAP cleanup after failure also failed", exc_info=True)


class ImapConnector:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        security: str = "ssl",
        mailbox: str = "INBOX",
        since: date | None = None,
        timeout: float = 30.0,
        batch_size: int = 50,
        resolved_ip: str | None = None,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        if security not in {"ssl", "starttls"}:
            raise ValueError("IMAP security must be 'ssl' or 'starttls'")
        if not 1 <= int(port) <= 65535:
            raise ValueError("IMAP port must be between 1 and 65535")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        if not mailbox:
            raise ValueError("IMAP mailbox is required")
        self.host = normalize_host(host)
        self.port = int(port)
        self.username = username
        self.password = password
        self.security = security
        self.mailbox = mailbox
        self.since = since
        self.timeout = timeout
        self.batch_size = batch_size
        self._resolved_ip = resolved_ip
        self._client_factory = client_factory

    def close(self) -> None:
        # Connections are opened and logged out inside fetch_batches().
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
                client = _PinnedIMAP4SSL(
                    self.host,
                    self.port,
                    resolved_ip=resolved_ip,
                    ssl_context=context,
                    timeout=self.timeout,
                )
            else:
                client = _PinnedIMAP4(
                    self.host,
                    self.port,
                    resolved_ip=resolved_ip,
                    timeout=self.timeout,
                )

        if self.security == "starttls":
            try:
                typ, _ = client.starttls(ssl_context=mailbox_ssl_context())
            except imaplib.IMAP4.abort as exc:
                text = str(exc).upper()
                if "TLS" in text or "NOT SUPPORTED" in text:
                    raise MailboxProtocolError(
                        "IMAP server refused STARTTLS or does not support it"
                    ) from exc
                raise RetryableMailboxError("IMAP connection aborted during STARTTLS") from exc
            except imaplib.IMAP4.error as exc:
                raise MailboxProtocolError("IMAP server refused STARTTLS") from exc
            if typ != "OK":
                raise MailboxProtocolError("IMAP server refused STARTTLS")
        return client

    def _connect(self) -> Any:
        client: Any = None
        try:
            client = self._new_client()
            try:
                typ, _ = client.login(self.username, self.password)
            except imaplib.IMAP4.abort as exc:
                raise RetryableMailboxError("IMAP connection aborted during login") from exc
            except imaplib.IMAP4.error as exc:
                raise MailboxAuthError(
                    "IMAP authentication failed; check the username and password/app password"
                ) from exc
            if typ != "OK":
                raise MailboxAuthError(
                    "IMAP authentication failed; check the username and password/app password"
                )
            return client
        except (
            MailboxAuthError,
            MailboxProtocolError,
            RetryableMailboxError,
            MailboxHostError,
            MailboxResolutionError,
        ):
            _shutdown_quietly(client)
            raise
        except ssl.SSLCertVerificationError as exc:
            _shutdown_quietly(client)
            raise MailboxProtocolError("IMAP TLS certificate verification failed") from exc
        except ssl.SSLError as exc:
            _shutdown_quietly(client)
            raise RetryableMailboxError("IMAP TLS handshake failed") from exc
        except imaplib.IMAP4.abort as exc:
            _shutdown_quietly(client)
            raise RetryableMailboxError("IMAP server aborted the connection") from exc
        except imaplib.IMAP4.error as exc:
            _shutdown_quietly(client)
            raise MailboxProtocolError("IMAP server rejected the connection") from exc
        except OSError as exc:
            _shutdown_quietly(client)
            raise RetryableMailboxError("Could not connect to IMAP server") from exc

    def fetch_batches(
        self, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        client = self._connect()
        try:
            yield from self._fetch_batches(client, cursor)
        except (MailboxAuthError, MailboxProtocolError, RetryableMailboxError):
            raise
        except imaplib.IMAP4.abort as exc:
            raise RetryableMailboxError("IMAP connection was aborted") from exc
        except imaplib.IMAP4.error as exc:
            raise MailboxProtocolError("IMAP server rejected a command") from exc
        except ssl.SSLCertVerificationError as exc:
            raise MailboxProtocolError("IMAP TLS certificate verification failed") from exc
        except (ssl.SSLError, OSError) as exc:
            raise RetryableMailboxError("IMAP connection failed") from exc
        finally:
            try:
                client.logout()
            except (imaplib.IMAP4.error, OSError, ssl.SSLError):
                _shutdown_quietly(client)

    def _fetch_batches(
        self, client: Any, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        # EXAMINE = read-only; importing must never alter mailbox flags.
        typ, _ = client.select(self.mailbox, readonly=True)
        if typ != "OK":
            raise MailboxProtocolError(
                f"IMAP mailbox {self.mailbox!r} could not be opened read-only"
            )

        _name, validity_data = client.response("UIDVALIDITY")
        if not validity_data or validity_data[0] is None:
            raise MailboxProtocolError("IMAP server did not report UIDVALIDITY")
        try:
            uidvalidity = int(validity_data[0])
        except (TypeError, ValueError) as exc:
            raise MailboxProtocolError("IMAP server returned an invalid UIDVALIDITY") from exc

        last_uid = 0
        if cursor.get("uidvalidity") == uidvalidity:
            try:
                last_uid = max(0, int(cursor.get("last_uid", 0)))
            except (TypeError, ValueError):
                last_uid = 0
        # A changed/absent UIDVALIDITY resets the cursor and re-lists the mailbox;
        # raw SHA-256 dedupe absorbs already-imported messages.

        if last_uid > 0:
            criteria = ["UID", f"{last_uid + 1}:*"]
        else:
            criteria = ["ALL"]
            if self.since is not None:
                criteria.extend(["SINCE", format_imap_date(self.since)])

        typ, search_data = client.uid("SEARCH", None, *criteria)
        if typ != "OK":
            raise MailboxProtocolError("IMAP UID SEARCH failed")
        # UID <n>:* always includes the highest UID even when it is <= last_uid.
        uids = sorted(uid for uid in _parse_search_uids(search_data) if uid > last_uid)

        if not uids:
            yield [], {"uidvalidity": uidvalidity, "last_uid": last_uid}
            return

        for start in range(0, len(uids), self.batch_size):
            batch_uids = uids[start : start + self.batch_size]
            uid_set = ",".join(str(uid) for uid in batch_uids)
            typ, fetch_data = client.uid("FETCH", uid_set, "(UID BODY.PEEK[])")
            if typ != "OK":
                raise MailboxProtocolError("IMAP UID FETCH failed")

            raw_by_uid = _parse_fetch_response(fetch_data)
            messages: list[FetchedMessage] = []
            for uid in batch_uids:
                raw = raw_by_uid.get(uid)
                if raw is None:
                    # Message was expunged between SEARCH and FETCH, or the server
                    # omitted it. Advance past it rather than wedging the mailbox.
                    logger.warning(
                        "IMAP UID %s in mailbox %r was not returned by FETCH; skipping",
                        uid,
                        self.mailbox,
                    )
                    continue
                if not raw:
                    logger.warning("IMAP UID %s returned an empty message; skipping", uid)
                    continue
                messages.append(
                    FetchedMessage(
                        provider_message_id=f"imap:{uidvalidity}:{uid}",
                        raw=raw,
                        folder=self.mailbox,
                    )
                )

            # UIDVALIDITY is part of provider_message_id so a UID reused after a
            # validity reset cannot collide with a different old message.
            yield messages, {"uidvalidity": uidvalidity, "last_uid": batch_uids[-1]}
