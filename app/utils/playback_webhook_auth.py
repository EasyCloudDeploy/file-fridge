"""Authentication for Plex/Tautulli playback webhooks."""

from __future__ import annotations

import hmac
import logging

from fastapi import HTTPException, Request, status

from app.config import settings
from app.security import verify_token

logger = logging.getLogger(__name__)


def _extract_credential(request: Request) -> str | None:
    authorization = request.headers.get("Authorization")
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return token

    for header_name in ("X-Playback-Webhook-Token", "X-Webhook-Token"):
        header_value = request.headers.get(header_name)
        if header_value and header_value.strip():
            return header_value.strip()

    query_token = request.query_params.get("token")
    if query_token and query_token.strip():
        return query_token.strip()

    return None


def _dedicated_token_matches(provided: str) -> bool:
    expected = settings.playback_webhook_token
    if not expected:
        return False
    return hmac.compare_digest(provided, expected)


def require_playback_webhook_auth(request: Request) -> None:
    """
    Accept either a valid JWT API token (Bearer) or the dedicated playback webhook secret.

    Plex webhooks cannot set custom headers; use ?token= with PLAYBACK_WEBHOOK_TOKEN.
    Tautulli may send Authorization: Bearer or X-Webhook-Token.
    """
    credential = _extract_credential(request)
    if not credential:
        logger.warning("Playback webhook rejected: missing credentials")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing playback webhook credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if _dedicated_token_matches(credential):
        return

    if verify_token(credential) is not None:
        return

    if settings.playback_webhook_token:
        hmac.compare_digest(credential, settings.playback_webhook_token)

    logger.warning("Playback webhook rejected: invalid credentials")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid playback webhook credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
