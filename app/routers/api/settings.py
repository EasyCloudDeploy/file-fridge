"""API routes for system settings management."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas import PlaybackWebhookSettingsUpdate, SMTPSettingsUpdate
from app.security import PermissionChecker
from app.services.instance_config_service import instance_config_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/settings", tags=["settings"])


@router.get("/config")
def get_config(
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[dict, Depends(PermissionChecker("notifiers"))],
):
    """Get global configuration and SMTP source information."""
    return instance_config_service.get_config_info(db)


@router.put("/smtp")
def update_smtp_config(
    smtp_data: SMTPSettingsUpdate,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[dict, Depends(PermissionChecker("notifiers"))],
):
    """Update global SMTP server settings."""
    config_info = instance_config_service.get_config_info(db)
    # Check if SMTP is configured via environment variables
    if config_info.get("smtp", {}).get("is_env_configured", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="SMTP is configured via environment variables and cannot be edited via the API",
        )

    instance_config_service.set_smtp_config(
        db=db,
        smtp_host=smtp_data.smtp_host,
        smtp_port=smtp_data.smtp_port or 587,
        smtp_user=smtp_data.smtp_user,
        smtp_password=smtp_data.smtp_password,
        smtp_sender=smtp_data.smtp_sender,
        smtp_use_tls=smtp_data.smtp_use_tls if smtp_data.smtp_use_tls is not None else True,
    )
    return {"message": "SMTP configuration updated successfully"}


@router.get("/playback-webhook")
def get_playback_webhook_settings(
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[dict, Depends(PermissionChecker("notifiers"))],
):
    """Return playback webhook configuration (never includes the plaintext token)."""
    return instance_config_service.get_playback_webhook_settings_info(db)


@router.put("/playback-webhook")
def update_playback_webhook_settings(
    body: PlaybackWebhookSettingsUpdate,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[dict, Depends(PermissionChecker("notifiers"))],
):
    """Update playback webhook path prefixes and pre-thaw count (DB only; env overrides ignored)."""
    try:
        incoming = instance_config_service._normalize_optional_prefix(body.incoming_path_prefix)
        local = instance_config_service._normalize_optional_prefix(body.local_path_prefix)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path prefix contains invalid null byte",
        ) from None

    info = instance_config_service.get_playback_webhook_settings_info(db)
    if not any(
        (
            info["can_edit_incoming_path_prefix"],
            info["can_edit_local_path_prefix"],
            info["can_edit_pre_thaw_next_episodes"],
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Playback webhook settings are fully managed by environment variables",
        )

    instance_config_service.set_playback_webhook_settings(
        db,
        incoming_path_prefix=incoming,
        local_path_prefix=local,
        pre_thaw_next_episodes=body.pre_thaw_next_episodes,
    )
    return {"message": "Playback webhook settings updated successfully"}


@router.post("/playback-webhook/token/rotate")
def rotate_playback_webhook_token(
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[dict, Depends(PermissionChecker("notifiers"))],
):
    """Generate a new dedicated playback webhook token (shown once)."""
    if instance_config_service.is_playback_webhook_token_env_configured():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Playback webhook token is configured via PLAYBACK_WEBHOOK_TOKEN "
                "and cannot be rotated via the API"
            ),
        )

    token = instance_config_service.rotate_playback_webhook_token(db)
    return JSONResponse(
        content={
            "token": token,
            "message": "Playback webhook token rotated successfully",
        },
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.delete("/playback-webhook/token")
def clear_playback_webhook_token(
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[dict, Depends(PermissionChecker("notifiers"))],
):
    """Clear the database-stored playback webhook token."""
    if instance_config_service.is_playback_webhook_token_env_configured():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Playback webhook token is configured via PLAYBACK_WEBHOOK_TOKEN "
                "and cannot be cleared via the API"
            ),
        )

    instance_config_service.clear_playback_webhook_token(db)
    return {"message": "Playback webhook token cleared successfully"}
