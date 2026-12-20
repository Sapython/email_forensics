"""Minimal shared API-key authentication for mailbox/import endpoints."""

from __future__ import annotations

import secrets

from email_forensics_kit import ConfigError, env_or_file
from fastapi import Header, HTTPException


def require_api_key(x_api_key: str = Header(default="", alias="X-API-Key")) -> None:
    try:
        expected = env_or_file("API_KEY")
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail="API key is not configured") from exc
    if not expected:
        # Fail closed: never expose mailbox or import endpoints without a key.
        raise HTTPException(status_code=503, detail="API key is not configured")
    if not secrets.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="invalid API key")
