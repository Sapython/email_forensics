"""Unit tests for mailbox import: crypto, OAuth, Gmail connector, tokens."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from app.crypto import decrypt_json, encrypt_json
from app.ingestion import oauth, sync
from app.ingestion.gmail import GmailAuthError, GmailConnector, decode_gmail_raw
from app.ingestion.oauth import (
    GMAIL_PROVIDER,
    gmail_redirect_uri,
    make_pkce,
    pop_oauth_state,
    save_oauth_state,
    tokens_for_storage,
)
from app.ingestion.sync import NeedsReauthError, ensure_access_token
from app.models import MailboxConnection
from email_forensics_kit import ConfigError


def _raw(subject: str) -> bytes:
    return (
        f"From: Sender <sender@example.com>\r\n"
        f"To: Analyst <analyst@example.com>\r\n"
        f"Subject: {subject}\r\n"
        f"Message-ID: <{subject}@example.com>\r\n"
        f"MIME-Version: 1.0\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Body for {subject}\r\n"
    ).encode()


def _encoded(raw: bytes) -> str:
    # Exercise Gmail's unpadded base64url form.
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_crypto_roundtrip_and_key_change(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOKEN_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "first-key")
    token = encrypt_json({"refresh_token": "secret", "n": 1})
    assert "secret" not in token
    assert decrypt_json(token) == {"refresh_token": "secret", "n": 1}

    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "second-key")
    with pytest.raises(ConfigError):
        decrypt_json(token)


def test_gmail_authorize_url_has_pkce_offline_consent_and_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GOOGLE_CLIENT_ID_FILE", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET_FILE", raising=False)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-123")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret-456")

    verifier, challenge = make_pkce()
    url = GMAIL_PROVIDER.build_authorize_url(
        redirect_uri="https://forensics.sapython.me/api/v1/oauth/gmail/callback",
        state="state-abc",
        challenge=challenge,
    )
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://accounts.google.com/o/oauth2/v2/auth"
    )
    assert query["client_id"] == ["client-123"]
    assert query["redirect_uri"] == [
        "https://forensics.sapython.me/api/v1/oauth/gmail/callback"
    ]
    assert query["response_type"] == ["code"]
    assert query["state"] == ["state-abc"]
    assert query["code_challenge"] == [challenge]
    assert query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["include_granted_scopes"] == ["true"]
    assert set(query["scope"][0].split()) == {
        "openid",
        "email",
        "https://www.googleapis.com/auth/gmail.readonly",
    }
    assert len(verifier) >= 43


def test_gmail_redirect_uri_prefers_explicit_then_public_api_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GMAIL_REDIRECT_URI", raising=False)
    monkeypatch.setenv("PUBLIC_API_URL", "https://forensics.sapython.me/")
    assert gmail_redirect_uri() == (
        "https://forensics.sapython.me/api/v1/oauth/gmail/callback"
    )
    monkeypatch.setenv(
        "GMAIL_REDIRECT_URI",
        "http://api.localhost:8080/api/v1/oauth/gmail/callback",
    )
    assert gmail_redirect_uri() == (
        "http://api.localhost:8080/api/v1/oauth/gmail/callback"
    )
    monkeypatch.delenv("GMAIL_REDIRECT_URI")
    monkeypatch.delenv("PUBLIC_API_URL")
    with pytest.raises(ConfigError):
        gmail_redirect_uri()


class _FakeStateRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def setex(self, key: str, ttl: int, value: str) -> bool:
        self.values[key] = value
        self.ttls[key] = ttl
        return True

    def getdel(self, key: str) -> str | None:
        return self.values.pop(key, None)


def test_oauth_state_is_stored_with_pkce_and_single_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeStateRedis()
    monkeypatch.setattr(oauth, "_redis", lambda: fake)

    state, challenge = save_oauth_state(
        {
            "provider": "gmail",
            "investigation_id": "inv-1",
            "display_name": "Case mailbox",
            "redirect_uri": "https://forensics.sapython.me/api/v1/oauth/gmail/callback",
        }
    )
    key = f"oauth:state:{state}"
    assert fake.ttls[key] == 600
    record = json.loads(fake.values[key])
    assert record["investigation_id"] == "inv-1"
    assert record["provider"] == "gmail"
    # Verify the stored verifier matches the challenge returned to Google.
    verifier = record["code_verifier"]
    computed = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert computed == challenge

    assert pop_oauth_state(state) == record
    assert pop_oauth_state(state) is None


def test_tokens_for_storage_normalizes_expiry_and_scope() -> None:
    before = int(time.time())
    stored = tokens_for_storage(
        {
            "access_token": "access",
            "refresh_token": "refresh",
            "expires_in": 3600,
            "scope": "openid email https://www.googleapis.com/auth/gmail.readonly",
            "token_type": "Bearer",
        }
    )
    assert stored["access_token"] == "access"
    assert stored["refresh_token"] == "refresh"
    assert before + 3600 <= stored["expires_at"] <= int(time.time()) + 3600
    assert stored["scopes"] == [
        "openid",
        "email",
        "https://www.googleapis.com/auth/gmail.readonly",
    ]


def test_decode_gmail_raw_handles_missing_padding() -> None:
    raw = _raw("padding")
    assert decode_gmail_raw(_encoded(raw)) == raw
    padded = base64.urlsafe_b64encode(raw).decode()
    assert decode_gmail_raw(padded) == raw


def test_gmail_initial_sync_paginates_and_only_checkpoints_history_at_end() -> None:
    requests: list[httpx.Request] = []
    messages = {"m1": _raw("one"), "m2": _raw("two"), "m3": _raw("three")}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer token-1"
        path = request.url.path
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "a@example.com", "historyId": "100"})
        if path.endswith("/messages"):
            if request.url.params.get("pageToken") == "page-2":
                return httpx.Response(200, json={"messages": [{"id": "m3"}]})
            assert request.url.params["labelIds"] == "INBOX"
            assert request.url.params["maxResults"] == "100"
            return httpx.Response(
                200,
                json={
                    "messages": [{"id": "m1"}, {"id": "m2"}],
                    "nextPageToken": "page-2",
                },
            )
        for message_id, raw in messages.items():
            if path.endswith(f"/messages/{message_id}"):
                assert request.url.params["format"] == "raw"
                return httpx.Response(200, json={"id": message_id, "raw": _encoded(raw)})
        raise AssertionError(f"unexpected request {request.url}")

    with GmailConnector("token-1", client=_mock_client(handler), batch_size=2) as connector:
        batches = list(connector.fetch_batches({}))

    assert [[m.provider_message_id for m in batch] for batch, _ in batches] == [
        ["m1", "m2"],
        ["m3"],
    ]
    # Mid-sync batch must not checkpoint history_id: a crash has to restart listing.
    assert batches[0][1] == {}
    assert batches[1][1] == {"history_id": "100"}
    assert [m.raw for batch, _ in batches for m in batch] == [
        messages["m1"],
        messages["m2"],
        messages["m3"],
    ]
    # Profile (capturing historyId) is fetched before listing any messages.
    assert requests[0].url.path.endswith("/profile")
    assert requests[1].url.path.endswith("/messages")
    assert [r.url.path.rsplit("/", 1)[-1] for r in requests[2:4]] == ["m1", "m2"]


def test_gmail_incremental_sync_keeps_old_cursor_until_all_pages_done() -> None:
    requests: list[httpx.Request] = []
    raw_by_id = {"m4": _raw("four"), "m5": _raw("five"), "m6": _raw("six")}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/history"):
            assert request.url.params["startHistoryId"] == "100"
            assert request.url.params["historyTypes"] == "messageAdded"
            assert request.url.params["labelId"] == "INBOX"
            if request.url.params.get("pageToken") == "h2":
                return httpx.Response(
                    200,
                    json={
                        "historyId": "105",
                        "history": [
                            {
                                "messagesAdded": [
                                    {"message": {"id": "m5"}},
                                    {"message": {"id": "m6"}},
                                ]
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "historyId": "105",
                    "history": [
                        {
                            "messagesAdded": [
                                {"message": {"id": "m4"}},
                                {"message": {"id": "m5"}},
                            ]
                        }
                    ],
                    "nextPageToken": "h2",
                },
            )
        for message_id, raw in raw_by_id.items():
            if path.endswith(f"/messages/{message_id}"):
                return httpx.Response(200, json={"id": message_id, "raw": _encoded(raw)})
        raise AssertionError(f"unexpected request {request.url}")

    with GmailConnector("token-1", client=_mock_client(handler), batch_size=2) as connector:
        batches = list(connector.fetch_batches({"history_id": "100"}))

    assert [[m.provider_message_id for m in batch] for batch, _ in batches] == [
        ["m4", "m5"],
        ["m6"],
    ]
    # Do not advance past page 1 until page 2 has also been processed.
    assert batches[0][1] == {"history_id": "100"}
    assert batches[1][1] == {"history_id": "105"}
    # Duplicate m5 from page 2 is not fetched twice.
    fetched_ids = [
        r.url.path.rsplit("/", 1)[-1]
        for r in requests
        if "/messages/" in r.url.path
    ]
    assert fetched_ids == ["m4", "m5", "m6"]


def test_gmail_incremental_skips_permanently_deleted_message_404() -> None:
    raw = _raw("still-here")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/history"):
            return httpx.Response(
                200,
                json={
                    "historyId": "101",
                    "history": [
                        {
                            "messagesAdded": [
                                {"message": {"id": "m-gone"}},
                                {"message": {"id": "m-ok"}},
                            ]
                        }
                    ],
                },
            )
        if path.endswith("/messages/m-gone"):
            return httpx.Response(404, json={"error": {"code": 404}})
        if path.endswith("/messages/m-ok"):
            return httpx.Response(200, json={"raw": _encoded(raw)})
        raise AssertionError(f"unexpected request {request.url}")

    with GmailConnector("token-1", client=_mock_client(handler)) as connector:
        batches = list(connector.fetch_batches({"history_id": "100"}))

    messages = [m for batch, _ in batches for m in batch]
    assert [m.provider_message_id for m in messages] == ["m-ok"]
    assert batches[-1][1] == {"history_id": "101"}


def test_gmail_expired_history_404_falls_back_to_initial_sync() -> None:
    raw = _raw("after-reset")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("/history"):
            return httpx.Response(404, json={"error": {"code": 404, "message": "not found"}})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"historyId": "200"})
        if path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "m7"}]})
        if path.endswith("/messages/m7"):
            return httpx.Response(200, json={"raw": _encoded(raw)})
        raise AssertionError(f"unexpected request {request.url}")

    with GmailConnector("token-1", client=_mock_client(handler)) as connector:
        batches = list(connector.fetch_batches({"history_id": "1"}))

    messages = [m for batch, _ in batches for m in batch]
    assert [m.provider_message_id for m in messages] == ["m7"]
    assert messages[0].raw == raw
    assert batches[-1][1] == {"history_id": "200"}
    assert calls[0].endswith("/history")
    assert calls[1].endswith("/profile")


def test_gmail_401_raises_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": 401}})

    with (
        GmailConnector("expired", client=_mock_client(handler)) as connector,
        pytest.raises(GmailAuthError),
    ):
        list(connector.fetch_batches({}))


class _FakeSession:
    def __init__(self) -> None:
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1


def _connection_with_secrets(monkeypatch: pytest.MonkeyPatch, secrets: dict[str, Any]) -> MailboxConnection:
    monkeypatch.delenv("TOKEN_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "sync-test-key")
    connection = MailboxConnection(
        id="conn-1",
        provider="gmail",
        display_name="Mailbox",
        investigation_id="inv-1",
        config={},
        cursor={},
        status="active",
        encrypted_secrets=encrypt_json(secrets),
    )
    return connection


def test_ensure_access_token_refreshes_and_keeps_missing_refresh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection_with_secrets(
        monkeypatch,
        {
            "access_token": "old",
            "refresh_token": "refresh-1",
            "expires_at": int(time.time()) - 10,
        },
    )
    session = _FakeSession()

    class _Provider:
        def refresh(self, *, refresh_token: str) -> dict[str, Any]:
            assert refresh_token == "refresh-1"
            return {
                "access_token": "new",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "openid email https://www.googleapis.com/auth/gmail.readonly",
            }

    monkeypatch.setattr(sync, "get_provider", lambda name: _Provider())
    assert ensure_access_token(session, connection) == "new"  # type: ignore[arg-type]
    stored = decrypt_json(connection.encrypted_secrets)
    assert stored["access_token"] == "new"
    assert stored["refresh_token"] == "refresh-1"
    assert stored["expires_at"] > int(time.time()) + 300
    assert session.commits == 1


def test_ensure_access_token_marks_reauth_on_invalid_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection_with_secrets(
        monkeypatch,
        {
            "access_token": "old",
            "refresh_token": "revoked",
            "expires_at": int(time.time()) - 10,
        },
    )
    session = _FakeSession()

    class _Provider:
        def refresh(self, *, refresh_token: str) -> dict[str, Any]:
            request = httpx.Request("POST", "https://oauth2.googleapis.com/token")
            response = httpx.Response(400, json={"error": "invalid_grant"}, request=request)
            raise httpx.HTTPStatusError("invalid_grant", request=request, response=response)

    monkeypatch.setattr(sync, "get_provider", lambda name: _Provider())
    with pytest.raises(NeedsReauthError):
        ensure_access_token(session, connection)  # type: ignore[arg-type]
    assert connection.status == "needs_reauth"


def test_ensure_access_token_requires_refresh_token_when_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection_with_secrets(
        monkeypatch,
        {"access_token": "old", "expires_at": int(time.time()) - 10},
    )
    with pytest.raises(NeedsReauthError):
        ensure_access_token(_FakeSession(), connection)  # type: ignore[arg-type]


def test_ensure_access_token_returns_unexpired_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection_with_secrets(
        monkeypatch,
        {
            "access_token": "still-valid",
            "refresh_token": "refresh-1",
            "expires_at": int(time.time()) + 3600,
        },
    )
    assert (
        ensure_access_token(_FakeSession(), connection)  # type: ignore[arg-type]
        == "still-valid"
    )
