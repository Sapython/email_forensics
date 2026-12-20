"""Encrypt OAuth tokens and mailbox secrets at rest with Fernet."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from email_forensics_kit import ConfigError, env_or_file


def _fernet() -> Fernet:
    # A dedicated key is preferred; falling back to APP_SECRET_KEY keeps local
    # setup simple. Rotating either key makes stored tokens undecryptable.
    secret = env_or_file("TOKEN_ENCRYPTION_KEY") or env_or_file("APP_SECRET_KEY")
    if not secret:
        raise ConfigError("TOKEN_ENCRYPTION_KEY or APP_SECRET_KEY must be set")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def encrypt_json(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return _fernet().encrypt(raw).decode()


def decrypt_json(token: str) -> dict[str, Any]:
    try:
        return json.loads(_fernet().decrypt(token.encode()))
    except InvalidToken as exc:
        raise ConfigError("Stored secret cannot be decrypted (key rotated?)") from exc
