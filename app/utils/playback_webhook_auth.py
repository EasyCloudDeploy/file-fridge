"""Authentication for Plex/Tautulli playback webhooks."""

from __future__ import annotations

import hmac
import logging

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import User
from app.security import PermissionChecker, verify_token

logger = logging.getLogger(__name__)


def _reject_invalid_credential() -> None:
    if settings.playback_webhook_token:
        hmac.compare_digest("", settings.playback_webhook_token)
    logger.warning("Playback webhook rejected: invalid credentials")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid playback webhook credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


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


def _validate_credential_format(credential: str) -> None:
    if "\x00" in credential:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid playback webhook credentials",
        )


def _dedicated_token_matches(provided: str) -> bool:
    expected = settings.playback_webhook_token
    if not expected:
        return False
    try:
        return hmac.compare_digest(provided, expected)
    except (TypeError, ValueError):
        return False


def _authorize_jwt_user(db: Session, credential: str) -> None:
    payload = verify_token(credential)
    if payload is None:
        _reject_invalid_credential()

    username: str | None = payload.get("sub")
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid playback webhook credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = db.query(User).filter(User.username == username).first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid playback webhook credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    if not PermissionChecker.check_permission(user, "files", "write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: thaw operations require files write access",
        )


def require_playback_webhook_auth(
    request: Request,
    db: Session = Depends(get_db),
) -> None:
    """
    Accept either a valid JWT API token (Bearer) or the dedicated playback webhook secret.

    JWTs must map to an active user with files:write (same bar as manual thaw APIs).
    Plex webhooks cannot set custom headers; use ?token= with PLAYBACK_WEBHOOK_TOKEN.
    """
    credential = _extract_credential(request)
    if not credential:
        logger.warning("Playback webhook rejected: missing credentials")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing playback webhook credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    _validate_credential_format(credential)

    if _dedicated_token_matches(credential):
        return

    _authorize_jwt_user(db, credential)
