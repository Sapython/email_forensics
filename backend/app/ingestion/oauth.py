"""Shared OAuth2 authorization-code + PKCE helpers and the Gmail provider."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import redis
from email_forensics_kit import ConfigError, env, env_or_file, redis_url
from sqlalchemy.orm import Session

from app.crypto import encrypt_json
from app.models import MailboxConnection

STATE_TTL_SECONDS = 600


@dataclass(slots=True)
class OAuthProvider:
    name: str
    authorize_url: str
    token_url: str
    scopes: list[str]
    client_id_env: str
    client_secret_env: str
    extra_authorize_params: dict[str, str] | None = None

    def client_id(self) -> str:
        value = env_or_file(self.client_id_env)
        if not value:
            raise ConfigError(f"{self.client_id_env} is not configured")
        return value

    def client_secret(self) -> str:
        value = env_or_file(self.client_secret_env)
        if not value:
            raise ConfigError(f"{self.client_secret_env} is not configured")
        return value

    def build_authorize_url(
        self, *, redirect_uri: str, state: str, challenge: str
    ) -> str:
        params = dict(self.extra_authorize_params or {})
        params.update(
            {
                "client_id": self.client_id(),
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(self.scopes),
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{self.authorize_url}?{urlencode(params)}"

    def exchange_code(
        self, *, code: str, redirect_uri: str, verifier: str
    ) -> dict[str, Any]:
        response = httpx.post(
            self.token_url,
            data={
                "client_id": self.client_id(),
                "client_secret": self.client_secret(),
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
            timeout=30.0,
        )
        response.raise_for_status()
        return response.json()

    def refresh(self, *, refresh_token: str) -> dict[str, Any]:
        response = httpx.post(
            self.token_url,
            data={
                "client_id": self.client_id(),
                "client_secret": self.client_secret(),
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=30.0,
        )
        response.raise_for_status()
        return response.json()


GMAIL_PROVIDER = OAuthProvider(
    name="gmail",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    scopes=[
        "openid",
        "email",
        "https://www.googleapis.com/auth/gmail.readonly",
    ],
    client_id_env="GOOGLE_CLIENT_ID",
    client_secret_env="GOOGLE_CLIENT_SECRET",
    extra_authorize_params={
        "access_type": "offline",
        "prompt": "consent",  # Google only returns a refresh token with consent.
        "include_granted_scopes": "true",
    },
)

PROVIDERS: dict[str, OAuthProvider] = {GMAIL_PROVIDER.name: GMAIL_PROVIDER}


def get_provider(name: str) -> OAuthProvider | None:
    return PROVIDERS.get(name)


def gmail_redirect_uri() -> str:
    explicit = env("GMAIL_REDIRECT_URI")
    if explicit:
        return explicit
    public_url = env("PUBLIC_API_URL")
    if public_url:
        return f"{public_url.rstrip('/')}/api/v1/oauth/gmail/callback"
    raise ConfigError("GMAIL_REDIRECT_URI or PUBLIC_API_URL must be configured")


def _redis() -> redis.Redis:
    # DB 0 is application state; Celery results use DB 1 by default.
    return redis.Redis.from_url(redis_url(db=0), decode_responses=True)


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def save_oauth_state(payload: dict[str, Any]) -> tuple[str, str]:
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(32)
    record = {**payload, "code_verifier": verifier}
    _redis().setex(
        f"oauth:state:{state}", STATE_TTL_SECONDS, json.dumps(record, separators=(",", ":"))
    )
    return state, challenge


def pop_oauth_state(state: str) -> dict[str, Any] | None:
    key = f"oauth:state:{state}"
    # GETDEL makes state single-use even under concurrent callbacks.
    raw = _redis().getdel(key)
    if raw is None:
        return None
    return json.loads(raw)


def tokens_for_storage(tokens: dict[str, Any]) -> dict[str, Any]:
    access_token = tokens.get("access_token")
    if not access_token:
        raise ValueError("token response did not include access_token")
    try:
        expires_in = int(tokens.get("expires_in", 3600))
    except (TypeError, ValueError):
        expires_in = 3600
    stored: dict[str, Any] = {
        "access_token": str(access_token),
        "expires_at": int(time.time()) + max(expires_in, 0),
        "token_type": str(tokens.get("token_type") or "Bearer"),
    }
    if tokens.get("refresh_token"):
        stored["refresh_token"] = str(tokens["refresh_token"])
    scope = tokens.get("scope")
    if isinstance(scope, str) and scope.strip():
        stored["scopes"] = scope.split()
    elif isinstance(tokens.get("scopes"), list):
        stored["scopes"] = [str(item) for item in tokens["scopes"]]
    return stored


def create_gmail_connection(
    session: Session,
    *,
    display_name: str,
    investigation_id: str,
    email_address: str,
    tokens: dict[str, Any],
) -> MailboxConnection:
    """Stage the connection so the caller can commit it with its initial job."""
    connection = MailboxConnection(
        provider="gmail",
        display_name=display_name,
        email_address=email_address,
        investigation_id=investigation_id,
        config={},
        encrypted_secrets=encrypt_json(tokens_for_storage(tokens)),
        cursor={},
        status="active",
    )
    session.add(connection)
    session.flush()
    return connection
