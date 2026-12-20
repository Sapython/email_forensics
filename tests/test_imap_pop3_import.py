"""Unit tests for IMAP/POP3 connectors, host safety, and connection API models."""

from __future__ import annotations

import imaplib
import poplib
import socket
import ssl
from datetime import UTC, date, datetime
from typing import Any

import pytest
from app.crypto import decrypt_json, encrypt_json
from app.ingestion.errors import (
    MailboxAuthError,
    MailboxHostError,
    MailboxProtocolError,
    MailboxResolutionError,
)
from app.ingestion.hosts import (
    mailbox_ssl_context,
    normalize_host,
    resolve_mailbox_address,
)
from app.ingestion.imap import ImapConnector, format_imap_date
from app.ingestion.pop3 import Pop3Connector
from app.ingestion.sync import build_connector
from app.models import MailboxConnection
from app.routes import connections as connections_route
from app.routes.connections import ConnectionCreate
from email_forensics_kit import ConfigError
from fastapi import HTTPException
from pydantic import ValidationError


class FakeImap:
    def __init__(
        self,
        *,
        uidvalidity: int = 100,
        uids: list[int],
        raw_by_uid: dict[int, bytes],
        omit_from_fetch: set[int] | None = None,
        password: str = "app-password",
    ) -> None:
        self.uidvalidity = uidvalidity
        self.uids = sorted(uids)
        self.raw_by_uid = raw_by_uid
        self.omit_from_fetch = omit_from_fetch or set()
        self.password = password
        self.calls: list[tuple[Any, ...]] = []
        self.logged_out = False
        self.shutdown_called = False

    def starttls(self, ssl_context=None) -> tuple[str, list[bytes]]:
        self.calls.append(("starttls", ssl_context))
        return "OK", [b"starttls ok"]

    def login(self, username: str, password: str) -> tuple[str, list[bytes]]:
        self.calls.append(("login", username))
        if password != self.password:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] invalid credentials")
        return "OK", [b"logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [str(len(self.uids)).encode()]

    def response(self, key: str):
        self.calls.append(("response", key))
        if key == "UIDVALIDITY":
            return key, [str(self.uidvalidity).encode()]
        return key, [None]

    def uid(self, command: str, *args: Any):
        self.calls.append(("uid", command, args))
        if command == "SEARCH":
            if "UID" in args:
                spec = str(args[args.index("UID") + 1])
                low = int(spec.split(":", 1)[0])
                result = [uid for uid in self.uids if uid >= low]
                # Mimic UID <n>:* returning the highest existing UID even when
                # that UID is below <n>.
                if not result and self.uids and self.uids[-1] < low:
                    result = [self.uids[-1]]
                return "OK", [b" ".join(str(uid).encode() for uid in result)]
            return "OK", [b" ".join(str(uid).encode() for uid in self.uids)]

        if command == "FETCH":
            uid_set = str(args[0])
            payload: list[Any] = []
            for token in uid_set.split(","):
                uid = int(token)
                if uid in self.raw_by_uid and uid not in self.omit_from_fetch:
                    raw = self.raw_by_uid[uid]
                    payload.append(
                        (f"{uid} (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw)
                    )
                    payload.append(b")")
            return "OK", payload
        raise AssertionError(f"unexpected UID command {command!r}")

    def logout(self) -> tuple[str, list[bytes]]:
        self.calls.append(("logout",))
        self.logged_out = True
        return "BYE", [b"logged out"]

    def shutdown(self) -> None:
        self.calls.append(("shutdown",))
        self.shutdown_called = True


def _raw(subject: str) -> bytes:
    return (
        f"From: Sender <sender@example.com>\r\n"
        f"To: Analyst <analyst@example.com>\r\n"
        f"Subject: {subject}\r\n"
        f"Message-ID: <{subject}@example.com>\r\n"
        f"MIME-Version: 1.0\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Body {subject}\r\n"
    ).encode()


def test_imap_initial_sync_batches_uses_readonly_examine_and_peek() -> None:
    raw = {uid: _raw(f"imap-{uid}") for uid in range(1, 6)}
    fake = FakeImap(uidvalidity=777, uids=[5, 3, 1, 2, 4], raw_by_uid=raw)
    connector = ImapConnector(
        host="imap.example.com",
        port=993,
        username="analyst@example.com",
        password="app-password",
        batch_size=2,
        client_factory=lambda: fake,
    )

    batches = list(connector.fetch_batches({}))
    connector.close()

    assert [[m.provider_message_id for m in batch] for batch, _ in batches] == [
        ["imap:777:1", "imap:777:2"],
        ["imap:777:3", "imap:777:4"],
        ["imap:777:5"],
    ]
    assert [cursor for _, cursor in batches] == [
        {"uidvalidity": 777, "last_uid": 2},
        {"uidvalidity": 777, "last_uid": 4},
        {"uidvalidity": 777, "last_uid": 5},
    ]
    assert [m.raw for batch, _ in batches for m in batch] == [raw[1], raw[2], raw[3], raw[4], raw[5]]
    assert all(m.folder == "INBOX" for batch, _ in batches for m in batch)

    assert ("select", "INBOX", True) in fake.calls
    assert ("uid", "SEARCH", (None, "ALL")) in fake.calls
    fetch_calls = [call for call in fake.calls if call[:2] == ("uid", "FETCH")]
    assert [call[2] for call in fetch_calls] == [
        ("1,2", "(UID BODY.PEEK[])"),
        ("3,4", "(UID BODY.PEEK[])"),
        ("5", "(UID BODY.PEEK[])"),
    ]
    assert not any(
        command in {"STORE", "COPY", "EXPUNGE", "MOVE"}
        for call in fake.calls
        if call[0] == "uid"
        for command in [call[1]]
    )
    assert fake.logged_out is True


def test_imap_incremental_filters_old_uid_and_ignores_star_tail() -> None:
    raw = {uid: _raw(f"imap-{uid}") for uid in range(1, 7)}
    fake = FakeImap(uidvalidity=100, uids=[1, 2, 3, 4, 5, 6], raw_by_uid=raw)
    connector = ImapConnector(
        host="imap.example.com",
        port=993,
        username="u",
        password="app-password",
        batch_size=10,
        client_factory=lambda: fake,
    )

    batches = list(connector.fetch_batches({"uidvalidity": 100, "last_uid": 5}))

    messages = [m for batch, _ in batches for m in batch]
    assert [m.provider_message_id for m in messages] == ["imap:100:6"]
    assert batches[-1][1] == {"uidvalidity": 100, "last_uid": 6}
    assert ("uid", "SEARCH", (None, "UID", "6:*")) in fake.calls

    # No new mail: some servers return the old highest UID for "UID 7:*".
    fake_old = FakeImap(uidvalidity=100, uids=[1, 2, 3, 4, 5], raw_by_uid=raw)
    connector2 = ImapConnector(
        host="imap.example.com",
        port=993,
        username="u",
        password="app-password",
        batch_size=10,
        client_factory=lambda: fake_old,
    )
    batches2 = list(connector2.fetch_batches({"uidvalidity": 100, "last_uid": 5}))
    assert [[m for m in batch] for batch, _ in batches2] == [[]]
    assert batches2[-1][1] == {"uidvalidity": 100, "last_uid": 5}
    assert ("uid", "SEARCH", (None, "UID", "6:*")) in fake_old.calls
    assert not any(call[:2] == ("uid", "FETCH") for call in fake_old.calls)


def test_imap_uidvalidity_reset_relists_with_since_and_new_provider_namespace() -> None:
    raw = {10: _raw("new-a"), 11: _raw("new-b")}
    fake = FakeImap(uidvalidity=200, uids=[10, 11], raw_by_uid=raw)
    connector = ImapConnector(
        host="imap.example.com",
        port=993,
        username="u",
        password="app-password",
        since=date(2024, 1, 5),
        batch_size=50,
        client_factory=lambda: fake,
    )

    batches = list(connector.fetch_batches({"uidvalidity": 100, "last_uid": 50}))

    messages = [m for batch, _ in batches for m in batch]
    assert [m.provider_message_id for m in messages] == ["imap:200:10", "imap:200:11"]
    assert batches[-1][1] == {"uidvalidity": 200, "last_uid": 11}
    assert ("uid", "SEARCH", (None, "ALL", "SINCE", "05-Jan-2024")) in fake.calls
    assert format_imap_date(date(2024, 12, 3)) == "03-Dec-2024"


def test_imap_missing_fetch_uid_is_skipped_without_wedging_cursor() -> None:
    raw = {uid: _raw(f"imap-{uid}") for uid in (1, 2, 3)}
    fake = FakeImap(
        uidvalidity=5, uids=[1, 2, 3], raw_by_uid=raw, omit_from_fetch={2}
    )
    connector = ImapConnector(
        host="imap.example.com",
        port=993,
        username="u",
        password="app-password",
        batch_size=2,
        client_factory=lambda: fake,
    )

    batches = list(connector.fetch_batches({}))

    assert [[m.provider_message_id for m in batch] for batch, _ in batches] == [
        ["imap:5:1"],
        ["imap:5:3"],
    ]
    assert [cursor for _, cursor in batches] == [
        {"uidvalidity": 5, "last_uid": 2},
        {"uidvalidity": 5, "last_uid": 3},
    ]


def test_imap_authentication_failure_is_classified_and_closes_client() -> None:
    fake = FakeImap(uids=[], raw_by_uid={}, password="right-password")
    connector = ImapConnector(
        host="imap.example.com",
        port=993,
        username="u",
        password="wrong-password",
        client_factory=lambda: fake,
    )
    with pytest.raises(MailboxAuthError):
        list(connector.fetch_batches({}))
    assert fake.shutdown_called is True
    assert fake.logged_out is False


def test_imap_protocol_error_logs_out() -> None:
    class FailingSelect(FakeImap):
        def select(self, mailbox: str = "INBOX", readonly: bool = False):
            self.calls.append(("select", mailbox, readonly))
            return "NO", [b"mailbox does not exist"]

    fake = FailingSelect(uidvalidity=1, uids=[], raw_by_uid={})
    connector = ImapConnector(
        host="imap.example.com",
        port=993,
        username="u",
        password="app-password",
        client_factory=lambda: fake,
    )
    with pytest.raises(MailboxProtocolError):
        list(connector.fetch_batches({}))
    assert fake.logged_out is True


class FakePop3:
    def __init__(
        self,
        *,
        uidls: list[tuple[int, str]],
        raw_by_number: dict[int, bytes],
        password: str = "app-password",
        uidl_supported: bool = True,
    ) -> None:
        self.uidls = uidls
        self.raw_by_number = raw_by_number
        self.password = password
        self.uidl_supported = uidl_supported
        self.calls: list[tuple[Any, ...]] = []
        self.quit_called = False
        self.closed = False

    def stls(self, context=None):
        self.calls.append(("stls", context))
        return b"+OK"

    def user(self, username: str):
        self.calls.append(("user", username))
        return b"+OK"

    def pass_(self, password: str):
        self.calls.append(("pass",))
        if password != self.password:
            raise poplib.error_proto("-ERR [AUTH] invalid credentials")
        return b"+OK"

    def uidl(self):
        self.calls.append(("uidl",))
        if not self.uidl_supported:
            raise poplib.error_proto("-ERR UIDL not supported")
        lines = [f"{number} {uid}".encode("ascii") for number, uid in self.uidls]
        return b"+OK", lines, 0

    def retr(self, number: int):
        self.calls.append(("retr", number))
        raw = self.raw_by_number[number]
        assert raw.endswith(b"\r\n")
        return b"+OK", raw[:-2].split(b"\r\n"), len(raw)

    def quit(self):
        self.calls.append(("quit",))
        self.quit_called = True
        return b"+OK"

    def close(self):
        self.calls.append(("close",))
        self.closed = True


def test_pop3_initial_sync_batches_by_uidl_and_never_deletes() -> None:
    raws = {1: _raw("pop-one"), 2: _raw("pop-two"), 3: _raw("pop-three")}
    fake = FakePop3(
        uidls=[(1, "uid-a"), (2, "uid-b"), (3, "uid-c")],
        raw_by_number=raws,
    )
    connector = Pop3Connector(
        host="pop.example.com",
        port=995,
        username="u",
        password="app-password",
        batch_size=2,
        client_factory=lambda: fake,
    )

    batches = list(connector.fetch_batches({}))

    assert [[m.provider_message_id for m in batch] for batch, _ in batches] == [
        ["pop3:uid-a", "pop3:uid-b"],
        ["pop3:uid-c"],
    ]
    assert [cursor for _, cursor in batches] == [
        {"uidls": ["uid-a", "uid-b"]},
        {"uidls": ["uid-a", "uid-b", "uid-c"]},
    ]
    assert [m.raw for batch, _ in batches for m in batch] == [
        raws[1],
        raws[2],
        raws[3],
    ]
    assert [call for call in fake.calls if call[0] == "retr"] == [
        ("retr", 1),
        ("retr", 2),
        ("retr", 3),
    ]
    assert not any(call[0] in {"dele", "rset"} for call in fake.calls)
    assert fake.quit_called is True


def test_pop3_incremental_skips_seen_uidls_and_handles_empty_maildrop() -> None:
    raws = {
        1: _raw("old-a"),
        2: _raw("old-b"),
        3: _raw("new-c"),
        4: _raw("new-d"),
    }
    fake = FakePop3(
        uidls=[(1, "a"), (2, "b"), (3, "c"), (4, "d")],
        raw_by_number=raws,
    )
    connector = Pop3Connector(
        host="pop.example.com",
        port=995,
        username="u",
        password="app-password",
        batch_size=10,
        client_factory=lambda: fake,
    )
    batches = list(
        connector.fetch_batches({"uidls": ["a", "b", "ignored-invalid", "a"]})
    )
    assert [m.provider_message_id for batch, _ in batches for m in batch] == [
        "pop3:c",
        "pop3:d",
    ]
    assert batches[-1][1] == {"uidls": ["a", "b", "ignored-invalid", "c", "d"]}
    assert [call[1] for call in fake.calls if call[0] == "retr"] == [3, 4]

    fake_empty = FakePop3(uidls=[(1, "a")], raw_by_number={1: _raw("old-a")})
    connector_empty = Pop3Connector(
        host="pop.example.com",
        port=995,
        username="u",
        password="app-password",
        client_factory=lambda: fake_empty,
    )
    empty_batches = list(connector_empty.fetch_batches({"uidls": ["a"]}))
    assert [batch for batch, _ in empty_batches] == [[]]
    assert empty_batches[-1][1] == {"uidls": ["a"]}
    assert not any(call[0] == "retr" for call in fake_empty.calls)
    assert fake_empty.quit_called is True


def test_pop3_uidl_unsupported_is_protocol_error() -> None:
    fake = FakePop3(
        uidls=[(1, "a")], raw_by_number={1: _raw("x")}, uidl_supported=False
    )
    connector = Pop3Connector(
        host="pop.example.com",
        port=995,
        username="u",
        password="app-password",
        client_factory=lambda: fake,
    )
    with pytest.raises(MailboxProtocolError):
        list(connector.fetch_batches({}))
    assert fake.quit_called is True


def test_pop3_auth_failure_is_classified_and_closes_client() -> None:
    fake = FakePop3(
        uidls=[], raw_by_number={}, password="right-password"
    )
    connector = Pop3Connector(
        host="pop.example.com",
        port=995,
        username="u",
        password="wrong-password",
        client_factory=lambda: fake,
    )
    with pytest.raises(MailboxAuthError):
        list(connector.fetch_batches({}))
    assert fake.closed is True
    assert fake.quit_called is False


def test_connectors_starttls_with_verified_tls_context() -> None:
    fake_imap = FakeImap(uids=[], raw_by_uid={})
    imap_connector = ImapConnector(
        host="imap.example.com",
        port=143,
        username="u",
        password="app-password",
        security="starttls",
        client_factory=lambda: fake_imap,
    )
    list(imap_connector.fetch_batches({}))
    starttls = next(call for call in fake_imap.calls if call[0] == "starttls")
    context = starttls[1]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True

    fake_pop = FakePop3(uidls=[], raw_by_number={})
    pop_connector = Pop3Connector(
        host="pop.example.com",
        port=110,
        username="u",
        password="app-password",
        security="starttls",
        client_factory=lambda: fake_pop,
    )
    list(pop_connector.fetch_batches({}))
    pop_stls = next(call for call in fake_pop.calls if call[0] == "stls")
    context = pop_stls[1]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_imap_starttls_not_supported_is_protocol_error() -> None:
    class NoStartTls(FakeImap):
        def starttls(self, ssl_context=None):
            self.calls.append(("starttls", ssl_context))
            raise imaplib.IMAP4.abort("TLS not supported by server")

    fake = NoStartTls(uids=[], raw_by_uid={})
    connector = ImapConnector(
        host="imap.example.com",
        port=143,
        username="u",
        password="app-password",
        security="starttls",
        client_factory=lambda: fake,
    )
    with pytest.raises(MailboxProtocolError):
        list(connector.fetch_batches({}))


def test_mailbox_ssl_context_always_verifies() -> None:
    context = mailbox_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_normalize_host_accepts_dns_ip_and_idn_but_rejects_urls() -> None:
    assert normalize_host("Mail.Example.COM.") == "mail.example.com"
    assert normalize_host("bücher.example") == "xn--bcher-kva.example"
    assert normalize_host("[2001:db8::1]") == "2001:db8::1"
    assert normalize_host("192.0.2.10") == "192.0.2.10"
    for bad in (
        "",
        " ",
        "imap://mail.example.com",
        "user@mail.example.com",
        "mail.example.com/path",
        "bad host",
        "-bad.example.com",
        "bad..example.com",
    ):
        with pytest.raises(MailboxHostError):
            normalize_host(bad)


def _fake_getaddrinfo(*addresses: str):
    def _resolver(host: str, port: int, *args: Any, **kwargs: Any):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
            for address in addresses
        ]

    return _resolver


def test_resolve_mailbox_address_blocks_non_public_and_mixed_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MAILBOX_ALLOW_PRIVATE_HOSTS", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34"))
    assert resolve_mailbox_address("mail.example.com", 993) == "93.184.216.34"

    for blocked in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "fc00::1"):
        monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(blocked))
        with pytest.raises(MailboxHostError):
            resolve_mailbox_address("mail.example.com", 993)

    # One private answer mixed with a public answer must reject the host.
    monkeypatch.setattr(
        socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34", "10.0.0.5")
    )
    with pytest.raises(MailboxHostError):
        resolve_mailbox_address("mail.example.com", 993)


def test_resolve_mailbox_address_allows_private_only_with_operator_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("127.0.0.1"))
    monkeypatch.delenv("MAILBOX_ALLOW_PRIVATE_HOSTS", raising=False)
    with pytest.raises(MailboxHostError):
        resolve_mailbox_address("localhost", 993)

    monkeypatch.setenv("MAILBOX_ALLOW_PRIVATE_HOSTS", "true")
    assert resolve_mailbox_address("localhost", 993) == "127.0.0.1"


def test_resolve_mailbox_address_prefers_ipv4_on_dual_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MAILBOX_ALLOW_PRIVATE_HOSTS", raising=False)

    def dual_stack(host: str, port: int, *args: Any, **kwargs: Any):
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", dual_stack)
    assert resolve_mailbox_address("mail.example.com", 993) == "93.184.216.34"


def test_resolve_mailbox_address_dns_failure_is_resolution_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_args: Any, **_kwargs: Any):
        raise socket.gaierror("name not known")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(MailboxResolutionError):
        resolve_mailbox_address("missing.example.com", 993)


def _imap_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "provider": "imap",
        "display_name": "Work mailbox",
        "investigation_id": "inv-1",
        "email_address": "analyst@example.com",
        "config": {
            "host": "imap.example.com",
            "security": "ssl",
            "mailbox": "INBOX",
            "batch_size": 25,
            "since": "2024-01-05",
        },
        "credentials": {"username": "analyst@example.com", "password": "app-password"},
    }
    payload.update(overrides)
    return payload


def test_connection_create_model_defaults_and_provider_validation() -> None:
    imap = ConnectionCreate.model_validate(_imap_payload())
    assert isinstance(imap.config, connections_route.ImapConfig)
    assert imap.config.port == 993
    assert imap.config.since == date(2024, 1, 5)

    imap_starttls = ConnectionCreate.model_validate(
        _imap_payload(
            config={
                "host": "imap.example.com",
                "security": "starttls",
                "mailbox": "Archive",
            }
        )
    )
    assert imap_starttls.config.port == 143

    pop3 = ConnectionCreate.model_validate(
        {
            "provider": "pop3",
            "display_name": "POP mailbox",
            "investigation_id": "inv-2",
            "config": {"host": "pop.example.com", "security": "starttls"},
            "credentials": {"username": "user@example.com", "password": "secret"},
        }
    )
    assert isinstance(pop3.config, connections_route.Pop3Config)
    assert pop3.config.port == 110

    pop3_ssl = ConnectionCreate.model_validate(
        {
            "provider": "pop3",
            "display_name": "POP mailbox",
            "investigation_id": "inv-2",
            "config": {"host": "pop.example.com"},
            "credentials": {"username": "user@example.com", "password": "secret"},
        }
    )
    assert pop3_ssl.config.port == 995

    with pytest.raises(ValidationError):
        ConnectionCreate.model_validate(
            _imap_payload(
                provider="pop3",
                config={"host": "pop.example.com", "mailbox": "INBOX"},
            )
        )
    with pytest.raises(ValidationError):
        ConnectionCreate.model_validate(
            _imap_payload(credentials={"username": "u", "password": "line1\nline2"})
        )
    with pytest.raises(ValidationError):
        ConnectionCreate.model_validate(_imap_payload(provider="gmail"))


class _FakeConnectionDB:
    def __init__(self) -> None:
        self.added: list[MailboxConnection] = []

    def add(self, obj: MailboxConnection) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        now = datetime.now(UTC)
        for index, obj in enumerate(self.added):
            if not getattr(obj, "id", None):
                obj.id = f"conn-test-{index}"
            if not getattr(obj, "created_at", None):
                obj.created_at = now
            if not getattr(obj, "updated_at", None):
                obj.updated_at = now

    def refresh(self, _obj: Any) -> None:
        return None


def test_create_connection_encrypts_credentials_and_redacts_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TOKEN_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "route-test-key")
    db = _FakeConnectionDB()
    payload = ConnectionCreate.model_validate(
        _imap_payload(email_address=None, display_name="  Work mailbox  ")
    )
    captured: dict[str, Any] = {}

    def fake_resolve(host: str, port: int) -> str:
        captured.update(host=host, port=port)
        return "93.184.216.34"

    monkeypatch.setattr(connections_route, "resolve_mailbox_address", fake_resolve)
    response = connections_route.create_connection(payload, db=db)  # type: ignore[arg-type]

    assert captured == {"host": "imap.example.com", "port": 993}
    assert response["provider"] == "imap"
    assert response["display_name"] == "Work mailbox"
    assert response["email_address"] == "analyst@example.com"
    assert response["investigation_id"] == "inv-1"
    assert response["config"]["since"] == "2024-01-05"
    assert "encrypted_secrets" not in response
    assert "app-password" not in str(response)
    assert len(db.added) == 1
    stored = db.added[0]
    assert "app-password" not in stored.encrypted_secrets
    assert decrypt_json(stored.encrypted_secrets) == {
        "username": "analyst@example.com",
        "password": "app-password",
    }
    assert stored.cursor == {}
    assert stored.status == "active"


def test_create_connection_rejects_blocked_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def blocked(_host: str, _port: int) -> str:
        raise MailboxHostError("non-public address")

    monkeypatch.setattr(connections_route, "resolve_mailbox_address", blocked)
    payload = ConnectionCreate.model_validate(_imap_payload())
    with pytest.raises(HTTPException) as caught:
        connections_route.create_connection(payload, db=_FakeConnectionDB())  # type: ignore[arg-type]
    assert caught.value.status_code == 400
    assert "non-public" in caught.value.detail


def test_connection_validation_errors_are_not_echoed_by_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.delenv("API_KEY_FILE", raising=False)
    monkeypatch.setenv("API_KEY", "test-key")
    marker = "DO_NOT_ECHO_THIS_PASSWORD_" * 80
    response = TestClient(app).post(
        "/api/v1/connections",
        headers={"X-API-Key": "test-key"},
        json=_imap_payload(
            credentials={"username": "analyst@example.com", "password": marker}
        ),
    )
    assert response.status_code == 422
    assert marker not in response.text
    assert "input" not in response.json()["detail"][0]


def test_sync_mode_uses_presence_of_any_provider_cursor() -> None:
    from unittest.mock import Mock

    from app.worker import create_sync_job

    session = Mock()
    connection = MailboxConnection(
        provider="imap", display_name="x", encrypted_secrets="x"
    )
    connection.cursor = {}
    assert create_sync_job(session, connection, "test").mode == "initial"
    connection.cursor = {"uidvalidity": 100, "last_uid": 0}
    assert create_sync_job(session, connection, "test").mode == "incremental"
    connection.provider = "pop3"
    connection.cursor = {"uidls": []}
    assert create_sync_job(session, connection, "test").mode == "incremental"
    connection.cursor = {}
    assert create_sync_job(session, connection, "test").mode == "initial"


def test_build_connector_supports_imap_and_pop3_encrypted_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TOKEN_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "builder-test-key")
    credentials = encrypt_json({"username": "user@example.com", "password": "secret"})

    imap_connection = MailboxConnection(
        provider="imap",
        display_name="IMAP",
        config={
            "host": "imap.example.com",
            "port": 143,
            "security": "starttls",
            "mailbox": "Archive",
            "since": "2024-01-05",
            "batch_size": 10,
        },
        encrypted_secrets=credentials,
    )
    connector = build_connector(None, imap_connection)  # type: ignore[arg-type]
    assert isinstance(connector, ImapConnector)
    assert connector.host == "imap.example.com"
    assert connector.port == 143
    assert connector.security == "starttls"
    assert connector.mailbox == "Archive"
    assert connector.since == date(2024, 1, 5)
    assert connector.batch_size == 10
    assert connector.username == "user@example.com"
    assert connector.password == "secret"

    pop_connection = MailboxConnection(
        provider="pop3",
        display_name="POP3",
        config={"host": "pop.example.com", "port": 995, "security": "ssl", "batch_size": 5},
        encrypted_secrets=credentials,
    )
    pop_connector = build_connector(None, pop_connection)  # type: ignore[arg-type]
    assert isinstance(pop_connector, Pop3Connector)
    assert pop_connector.host == "pop.example.com"
    assert pop_connector.batch_size == 5

    bad = MailboxConnection(
        provider="imap",
        display_name="bad",
        config={"port": 993},
        encrypted_secrets=credentials,
    )
    with pytest.raises(ConfigError):
        build_connector(None, bad)  # type: ignore[arg-type]
