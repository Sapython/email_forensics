"""Gmail OAuth2 authorization and callback routes."""

from __future__ import annotations

import logging
from typing import Annotated

import httpx
import redis
from email_forensics_kit import ConfigError
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import require_api_key
from app.db import get_db
from app.ingestion.gmail import GmailAuthError, GmailConnector
from app.ingestion.oauth import (
    create_gmail_connection,
    get_provider,
    gmail_redirect_uri,
    pop_oauth_state,
    save_oauth_state,
)
from app.validation import INVESTIGATION_ID_PATTERN

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/oauth", tags=["oauth"])

InvestigationId = Annotated[
    str,
    Query(min_length=1, max_length=64, pattern=INVESTIGATION_ID_PATTERN),
]


@router.get("/{provider_name}/authorize", dependencies=[Depends(require_api_key)])
def authorize_gmail(
    provider_name: str,
    investigation_id: InvestigationId,
    display_name: str | None = Query(default=None, max_length=200),
) -> dict:
    provider = get_provider(provider_name)
    if provider is None:
        raise HTTPException(status_code=404, detail="unsupported OAuth provider")

    try:
        # Validate both credentials up front so setup errors surface here.
        provider.client_id()
        provider.client_secret()
        redirect_uri = gmail_redirect_uri()
        state, challenge = save_oauth_state(
            {
                "provider": provider.name,
                "investigation_id": investigation_id,
                "display_name": (display_name or "").strip() or "Gmail mailbox",
                "redirect_uri": redirect_uri,
            }
        )
        authorize_url = provider.build_authorize_url(
            redirect_uri=redirect_uri,
            state=state,
            challenge=challenge,
        )
    except ConfigError as exc:
        raise HTTPException(
            status_code=503, detail="Gmail OAuth is not configured on this server"
        ) from exc
    except redis.RedisError as exc:
        raise HTTPException(
            status_code=503, detail="OAuth state store is unavailable; try again"
        ) from exc

    return {"authorize_url": authorize_url}


@router.get("/{provider_name}/callback")
def gmail_callback(
    provider_name: str,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> dict:
    """Handle Google's browser redirect.

    This endpoint intentionally does not require X-API-Key: Google's redirect
    cannot attach one. Security comes from the single-use, short-lived,
    unguessable OAuth state created by the API-key-protected authorize route.
    """

    provider = get_provider(provider_name)
    if provider is None:
        raise HTTPException(status_code=404, detail="unsupported OAuth provider")

    if error:
        if state:
            try:
                pop_oauth_state(state)
            except redis.RedisError:
                pass
        raise HTTPException(
            status_code=400, detail=f"Google authorization failed: {error[:100]}"
        )
    if not code or not state:
        raise HTTPException(status_code=400, detail="missing code or state")

    try:
        record = pop_oauth_state(state)
    except redis.RedisError as exc:
        raise HTTPException(
            status_code=503, detail="OAuth state store is unavailable; try again"
        ) from exc
    if not isinstance(record, dict) or record.get("provider") != provider.name:
        raise HTTPException(status_code=400, detail="invalid or expired state")

    required = ("investigation_id", "display_name", "redirect_uri", "code_verifier")
    if any(not isinstance(record.get(key), str) or not record[key] for key in required):
        raise HTTPException(status_code=400, detail="invalid OAuth state payload")

    try:
        tokens = provider.exchange_code(
            code=code,
            redirect_uri=record["redirect_uri"],
            verifier=record["code_verifier"],
        )
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Gmail token exchange failed with HTTP %s", exc.response.status_code
        )
        if exc.response.status_code >= 500:
            raise HTTPException(
                status_code=502, detail="Google token endpoint is unavailable"
            ) from exc
        raise HTTPException(
            status_code=400,
            detail="Google rejected the authorization code; start the connection again",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("Gmail token exchange network error: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502, detail="Could not reach Google token endpoint"
        ) from exc

    access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise HTTPException(
            status_code=502, detail="Google token response did not include an access token"
        )

    try:
        with GmailConnector(access_token) as gmail:
            profile = gmail.profile()
    except GmailAuthError as exc:
        raise HTTPException(
            status_code=400, detail="Gmail read-only access was not granted"
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("Gmail profile lookup failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502, detail="Could not read the Gmail account profile"
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail="Invalid Gmail profile response") from exc

    email_address = profile.get("emailAddress") if isinstance(profile, dict) else None
    if not isinstance(email_address, str) or not email_address:
        raise HTTPException(
            status_code=502, detail="Gmail profile did not include an email address"
        )

    try:
        connection = create_gmail_connection(
            db,
            display_name=record["display_name"][:200],
            investigation_id=record["investigation_id"],
            email_address=email_address[:320],
            tokens=tokens,
        )
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Invalid Google token response") from exc

    from app.worker import create_sync_job, dispatch_sync_job

    job = create_sync_job(db, connection, record["investigation_id"])
    db.commit()
    dispatch_sync_job(job.id)

    return {
        "connection_id": connection.id,
        "email_address": connection.email_address,
        "investigation_id": connection.investigation_id,
        "display_name": connection.display_name,
        "status": connection.status,
        "import_job_id": job.id,
    }
