"""Plex integration settings (mixed into InstanceConfigService)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from app.config import settings
from app.models import InstanceMetadata
from app.utils.env_vars import env_var_is_set, env_var_raw_value, settings_field_explicitly_set

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


class PlexInstanceConfigMixin:
    @staticmethod
    def _validate_plex_url(url: str | None) -> str | None:
        if url is None:
            return None
        stripped = url.strip()
        if not stripped:
            return None
        if "\x00" in stripped:
            msg = "URL contains invalid null byte"
            raise ValueError(msg)
        parsed = urlparse(stripped)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            msg = "Plex URL must be an http or https URL with a host"
            raise ValueError(msg)
        return stripped.rstrip("/")

    def is_plex_enabled_env_configured(self) -> bool:
        if env_var_is_set("PLEX_ENABLED"):
            return True
        return settings_field_explicitly_set(settings, "plex_enabled")

    def is_plex_url_env_configured(self) -> bool:
        if env_var_is_set("PLEX_URL"):
            return True
        return settings_field_explicitly_set(settings, "plex_url")

    def is_plex_token_env_configured(self) -> bool:
        if env_var_is_set("PLEX_TOKEN"):
            return True
        return settings_field_explicitly_set(settings, "plex_token") and bool(settings.plex_token)

    def is_plex_sync_interval_env_configured(self) -> bool:
        if env_var_is_set("PLEX_SYNC_INTERVAL_MINUTES"):
            return True
        return settings_field_explicitly_set(settings, "plex_sync_interval_minutes")

    def is_plex_incoming_path_env_configured(self) -> bool:
        if env_var_is_set("PLEX_INCOMING_PATH_PREFIX"):
            return True
        return settings_field_explicitly_set(settings, "plex_incoming_path_prefix")

    def is_plex_local_path_env_configured(self) -> bool:
        if env_var_is_set("PLEX_LOCAL_PATH_PREFIX"):
            return True
        return settings_field_explicitly_set(settings, "plex_local_path_prefix")

    def is_plex_keep_hot_collections_env_configured(self) -> bool:
        if env_var_is_set("PLEX_KEEP_HOT_COLLECTIONS"):
            return True
        return settings_field_explicitly_set(settings, "plex_keep_hot_collections")

    def is_plex_keep_hot_labels_env_configured(self) -> bool:
        if env_var_is_set("PLEX_KEEP_HOT_LABELS"):
            return True
        return settings_field_explicitly_set(settings, "plex_keep_hot_labels")

    def is_plex_protect_on_deck_env_configured(self) -> bool:
        if env_var_is_set("PLEX_PROTECT_ON_DECK"):
            return True
        return settings_field_explicitly_set(settings, "plex_protect_on_deck")

    def is_plex_protect_active_sessions_env_configured(self) -> bool:
        if env_var_is_set("PLEX_PROTECT_ACTIVE_SESSIONS"):
            return True
        return settings_field_explicitly_set(settings, "plex_protect_active_sessions")

    def get_plex_enabled(self, db: Session) -> bool:
        if self.is_plex_enabled_env_configured():
            return bool(settings.plex_enabled)
        metadata = self._metadata_row(db)
        return bool(metadata and metadata.plex_enabled)

    def get_plex_url(self, db: Session) -> str | None:
        if self.is_plex_url_env_configured():
            return self._validate_plex_url(settings.plex_url)
        metadata = self._metadata_row(db)
        if metadata and metadata.plex_url:
            return metadata.plex_url
        return None

    def get_plex_token(self, db: Session) -> str | None:
        if self.is_plex_token_env_configured():
            if env_var_is_set("PLEX_TOKEN"):
                return env_var_raw_value("PLEX_TOKEN")
            return settings.plex_token
        metadata = self._metadata_row(db)
        if metadata:
            return metadata.plex_token
        return None

    def get_plex_sync_interval_minutes(self, db: Session) -> int:
        if self.is_plex_sync_interval_env_configured():
            return max(5, min(int(settings.plex_sync_interval_minutes), 1440))
        metadata = self._metadata_row(db)
        if metadata and metadata.plex_sync_interval_minutes is not None:
            return max(5, min(metadata.plex_sync_interval_minutes, 1440))
        return 60

    def get_plex_path_prefixes(self, db: Session) -> tuple[str | None, str | None]:
        incoming: str | None
        local: str | None
        if self.is_plex_incoming_path_env_configured():
            incoming = settings.plex_incoming_path_prefix
        else:
            metadata = self._metadata_row(db)
            incoming = metadata.plex_incoming_path_prefix if metadata else None
        if self.is_plex_local_path_env_configured():
            local = settings.plex_local_path_prefix
        else:
            metadata = self._metadata_row(db)
            local = metadata.plex_local_path_prefix if metadata else None
        if incoming and local:
            return incoming, local
        return (
            self.get_playback_webhook_incoming_path_prefix(db),
            self.get_playback_webhook_local_path_prefix(db),
        )

    def get_plex_keep_hot_collections(self, db: Session) -> str | None:
        if self.is_plex_keep_hot_collections_env_configured():
            return settings.plex_keep_hot_collections
        metadata = self._metadata_row(db)
        return metadata.plex_keep_hot_collections if metadata else None

    def get_plex_keep_hot_labels(self, db: Session) -> str | None:
        if self.is_plex_keep_hot_labels_env_configured():
            return settings.plex_keep_hot_labels
        metadata = self._metadata_row(db)
        return metadata.plex_keep_hot_labels if metadata else None

    def get_plex_protect_on_deck(self, db: Session) -> bool:
        if not self.get_plex_enabled(db):
            return False
        if self.is_plex_protect_on_deck_env_configured():
            return bool(settings.plex_protect_on_deck)
        metadata = self._metadata_row(db)
        if metadata and metadata.plex_protect_on_deck is not None:
            return bool(metadata.plex_protect_on_deck)
        return True

    def get_plex_protect_active_sessions(self, db: Session) -> bool:
        if not self.get_plex_enabled(db):
            return False
        if self.is_plex_protect_active_sessions_env_configured():
            return bool(settings.plex_protect_active_sessions)
        metadata = self._metadata_row(db)
        if metadata and metadata.plex_protect_active_sessions is not None:
            return bool(metadata.plex_protect_active_sessions)
        return True

    def get_plex_token_source(self, db: Session) -> str:
        if self.is_plex_token_env_configured():
            return "env"
        metadata = self._metadata_row(db)
        if metadata and metadata.plex_token_encrypted and metadata.plex_token:
            return "db"
        return "none"

    def get_plex_settings_info(self, db: Session) -> dict[str, Any]:
        metadata = self._metadata_row(db)
        token_source = self.get_plex_token_source(db)
        incoming_db = metadata.plex_incoming_path_prefix if metadata else None
        local_db = metadata.plex_local_path_prefix if metadata else None
        incoming, local = self.get_plex_path_prefixes(db)

        incoming_source = (
            "env"
            if self.is_plex_incoming_path_env_configured()
            else (
                "db"
                if incoming_db
                else ("playback" if self.get_playback_webhook_incoming_path_prefix(db) else "none")
            )
        )
        local_source = (
            "env"
            if self.is_plex_local_path_env_configured()
            else (
                "db"
                if local_db
                else ("playback" if self.get_playback_webhook_local_path_prefix(db) else "none")
            )
        )

        return {
            "plex_enabled": self.get_plex_enabled(db),
            "plex_enabled_source": (
                "env"
                if self.is_plex_enabled_env_configured()
                else ("db" if metadata and metadata.plex_enabled else "default")
            ),
            "plex_url": self.get_plex_url(db),
            "plex_url_source": (
                "env"
                if self.is_plex_url_env_configured()
                else ("db" if metadata and metadata.plex_url else "none")
            ),
            "token_configured": token_source in ("env", "db"),
            "token_source": token_source,
            "is_token_env_configured": self.is_plex_token_env_configured(),
            "plex_sync_interval_minutes": self.get_plex_sync_interval_minutes(db),
            "plex_sync_interval_minutes_source": (
                "env"
                if self.is_plex_sync_interval_env_configured()
                else (
                    "db"
                    if metadata and metadata.plex_sync_interval_minutes is not None
                    else "default"
                )
            ),
            "incoming_path_prefix": incoming,
            "incoming_path_prefix_source": incoming_source,
            "local_path_prefix": local,
            "local_path_prefix_source": local_source,
            "plex_keep_hot_collections": self.get_plex_keep_hot_collections(db),
            "plex_keep_hot_collections_source": (
                "env"
                if self.is_plex_keep_hot_collections_env_configured()
                else ("db" if metadata and metadata.plex_keep_hot_collections else "none")
            ),
            "plex_keep_hot_labels": self.get_plex_keep_hot_labels(db),
            "plex_keep_hot_labels_source": (
                "env"
                if self.is_plex_keep_hot_labels_env_configured()
                else ("db" if metadata and metadata.plex_keep_hot_labels else "none")
            ),
            "plex_protect_on_deck": self.get_plex_protect_on_deck(db),
            "plex_protect_on_deck_source": (
                "env"
                if self.is_plex_protect_on_deck_env_configured()
                else ("db" if metadata and metadata.plex_protect_on_deck is not None else "default")
            ),
            "plex_protect_active_sessions": self.get_plex_protect_active_sessions(db),
            "plex_protect_active_sessions_source": (
                "env"
                if self.is_plex_protect_active_sessions_env_configured()
                else (
                    "db"
                    if metadata and metadata.plex_protect_active_sessions is not None
                    else "default"
                )
            ),
            "can_edit_plex_enabled": not self.is_plex_enabled_env_configured(),
            "can_edit_plex_url": not self.is_plex_url_env_configured(),
            "can_edit_token": not self.is_plex_token_env_configured(),
            "can_edit_plex_sync_interval_minutes": not self.is_plex_sync_interval_env_configured(),
            "can_edit_incoming_path_prefix": not self.is_plex_incoming_path_env_configured(),
            "can_edit_local_path_prefix": not self.is_plex_local_path_env_configured(),
            "can_edit_plex_keep_hot_collections": not self.is_plex_keep_hot_collections_env_configured(),
            "can_edit_plex_keep_hot_labels": not self.is_plex_keep_hot_labels_env_configured(),
            "can_edit_plex_protect_on_deck": not self.is_plex_protect_on_deck_env_configured(),
            "can_edit_plex_protect_active_sessions": not (
                self.is_plex_protect_active_sessions_env_configured()
            ),
        }

    def set_plex_settings(
        self,
        db: Session,
        *,
        plex_enabled: bool | None,
        plex_url: str | None,
        plex_token: str | None,
        plex_sync_interval_minutes: int,
        incoming_path_prefix: str | None,
        local_path_prefix: str | None,
        plex_keep_hot_collections: str | None,
        plex_keep_hot_labels: str | None,
        plex_protect_on_deck: bool | None,
        plex_protect_active_sessions: bool | None,
    ) -> InstanceMetadata:
        metadata = self._ensure_metadata(db)
        if not self.is_plex_enabled_env_configured() and plex_enabled is not None:
            metadata.plex_enabled = plex_enabled
        if not self.is_plex_url_env_configured():
            metadata.plex_url = self._validate_plex_url(plex_url)
        if not self.is_plex_token_env_configured() and plex_token is not None:
            metadata.plex_token = plex_token if plex_token else None
        if not self.is_plex_sync_interval_env_configured():
            metadata.plex_sync_interval_minutes = max(5, min(plex_sync_interval_minutes, 1440))
        if not self.is_plex_incoming_path_env_configured():
            metadata.plex_incoming_path_prefix = self._normalize_optional_prefix(
                incoming_path_prefix
            )
        if not self.is_plex_local_path_env_configured():
            metadata.plex_local_path_prefix = self._normalize_optional_prefix(local_path_prefix)
        if not self.is_plex_keep_hot_collections_env_configured():
            metadata.plex_keep_hot_collections = plex_keep_hot_collections
        if not self.is_plex_keep_hot_labels_env_configured():
            metadata.plex_keep_hot_labels = plex_keep_hot_labels
        if not self.is_plex_protect_on_deck_env_configured() and plex_protect_on_deck is not None:
            metadata.plex_protect_on_deck = plex_protect_on_deck
        if (
            not self.is_plex_protect_active_sessions_env_configured()
            and plex_protect_active_sessions is not None
        ):
            metadata.plex_protect_active_sessions = plex_protect_active_sessions
        db.commit()
        db.refresh(metadata)
        return metadata

    def clear_plex_token(self, db: Session) -> None:
        metadata = self._ensure_metadata(db)
        metadata.plex_token = None
        db.commit()
        db.refresh(metadata)
