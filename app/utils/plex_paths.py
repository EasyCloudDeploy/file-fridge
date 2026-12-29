"""Path translation for Plex Media Server file paths."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config import settings

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


def _effective_plex_path_prefixes(db: Session | None = None) -> tuple[str | None, str | None]:
    if db is not None:
        from app.services.instance_config_service import instance_config_service

        return instance_config_service.get_plex_path_prefixes(db)
    return settings.plex_incoming_path_prefix, settings.plex_local_path_prefix


def translate_plex_media_path(raw_path: str, db: Session | None = None) -> str:
    """Replace configured incoming path prefix with the local filesystem prefix."""
    if not raw_path:
        return raw_path
    if "\x00" in raw_path:
        msg = "Path contains invalid null byte"
        raise ValueError(msg)
    normalized = raw_path.strip()
    incoming, local = _effective_plex_path_prefixes(db)
    if not incoming or not local:
        return normalized

    incoming_prefix = incoming.rstrip("/")
    local_prefix = local.rstrip("/")
    if normalized == incoming_prefix or normalized.startswith(f"{incoming_prefix}/"):
        suffix = normalized[len(incoming_prefix) :]
        if suffix and not suffix.startswith("/"):
            suffix = f"/{suffix}"
        return f"{local_prefix}{suffix}"
    return normalized
