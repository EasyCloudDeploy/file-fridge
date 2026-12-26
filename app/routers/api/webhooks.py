"""Webhook endpoints for external media servers (Plex, Tautulli)."""

from __future__ import annotations

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas import PlaybackWebhookResponse
from app.services.playback_webhook_parser import (
    detect_and_parse_json,
    parse_multipart_plex_payload,
)
from app.services.playback_webhook_service import playback_webhook_service
from app.utils.playback_webhook_auth import require_playback_webhook_auth
from app.utils.sanitization import redact_sensitive_url

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])


async def _read_playback_event(request: Request):
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        form = await request.form()
        payload_field = form.get("payload")
        if not payload_field:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing Plex payload field",
            )
        try:
            return parse_multipart_plex_payload(str(payload_field))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    body = await request.body()
    if not body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty webhook body")
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON webhook body",
        ) from exc
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook JSON body must be an object",
        )
    return detect_and_parse_json(data)


async def _process_playback_webhook(request: Request, db: Session) -> PlaybackWebhookResponse:
    try:
        event = await _read_playback_event(request)
        result = playback_webhook_service.handle_event(db, event)
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Playback webhook failed for %s %s",
            request.method,
            redact_sensitive_url(str(request.url)),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Playback webhook processing failed",
        ) from None

    return PlaybackWebhookResponse(
        status="accepted",
        ignored=result.ignored,
        message=result.message,
        queued=result.queued,
        duplicates=result.duplicates,
        skipped=result.skipped,
    )


@router.post(
    "/playback",
    response_model=PlaybackWebhookResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def playback_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_playback_webhook_auth)],
):
    """
    Unified playback webhook for Plex (multipart payload) and Tautulli (JSON).

    Authenticate with Authorization: Bearer (JWT API token or PLAYBACK_WEBHOOK_TOKEN),
    X-Playback-Webhook-Token, or ?token= for Plex URL-only webhooks.
    """
    return await _process_playback_webhook(request, db)


@router.post(
    "/plex",
    response_model=PlaybackWebhookResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def plex_playback_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_playback_webhook_auth)],
):
    """Alias for Plex media server webhooks (multipart payload)."""
    return await _process_playback_webhook(request, db)


@router.post(
    "/tautulli",
    response_model=PlaybackWebhookResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def tautulli_playback_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_playback_webhook_auth)],
):
    """Alias for Tautulli JSON playback webhooks."""
    return await _process_playback_webhook(request, db)
