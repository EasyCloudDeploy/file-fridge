"""Plex integration settings (mixed into InstanceConfigService)."""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from app.config import settings
from app.models import InstanceMetadata
from app.utils.env_vars import env_var_is_set, env_var_raw_value, settings_field_explicitly_set

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


class PlexSettingsOriginChangeError(ValueError):
    """Plex URL origin change would redirect credentials to a new host."""


class PlexInstanceConfigMixin:
    @staticmethod
    def _host_ip_address(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        if not host:
            return None
        normalized = host.strip("[]").split("%", 1)[0]
        try:
            return ipaddress.ip_address(normalized)
        except ValueError:
            return None

    @staticmethod
    def _ip_blocked_for_ssrf(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return bool(
            addr.is_link_local or addr.is_unspecified or addr.is_multicast or addr.is_reserved
        )

    @staticmethod
    def _is_loopback_or_private_host(host: str | None) -> bool:
        if not host:
            return False
        if host.casefold() == "localhost":
            return True
        addr = PlexInstanceConfigMixin._host_ip_address(host)
        if addr is None:
            return False
        if PlexInstanceConfigMixin._ip_blocked_for_ssrf(addr):
            return False
        return addr.is_loopback or addr.is_private

    @staticmethod
    def _plex_url_origin(url: str | None) -> tuple[str, str, int] | None:
        if not url:
            return None
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.hostname:
            return None
        scheme = parsed.scheme.lower()
        host = parsed.hostname.lower()
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else 80
        return (scheme, host, port)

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
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.params:
            msg = "Plex URL must not include userinfo, query, fragment, or params"
            raise ValueError(msg)
        addr = PlexInstanceConfigMixin._host_ip_address(parsed.hostname)
        if addr is not None:
            if PlexInstanceConfigMixin._ip_blocked_for_ssrf(addr):
                msg = "Plex URL host IP is not allowed"
                raise ValueError(msg)
            if parsed.scheme == "http" and not (addr.is_loopback or addr.is_private):
                msg = "HTTP Plex URLs are only allowed for localhost or private networks; use https"
                raise ValueError(msg)
        elif parsed.scheme == "http" and not PlexInstanceConfigMixin._is_loopback_or_private_host(
            parsed.hostname
        ):
            msg = "HTTP Plex URLs are only allowed for localhost or private networks; use https"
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

    def _plex_db_path_prefixes(self, db: Session) -> tuple[str | None, str | None]:
        metadata = self._metadata_row(db)
        if not metadata:
            return None, None
        return metadata.plex_incoming_path_prefix, metadata.plex_local_path_prefix

    def get_plex_path_prefixes(self, db: Session) -> tuple[str | None, str | None]:
        incoming_db, local_db = self._plex_db_path_prefixes(db)
        incoming = (
            settings.plex_incoming_path_prefix
            if self.is_plex_incoming_path_env_configured()
            else incoming_db
        )
        local = (
            settings.plex_local_path_prefix
            if self.is_plex_local_path_env_configured()
            else local_db
        )
        if incoming and local:
            return incoming, local
        return (
            self.get_playback_webhook_incoming_path_prefix(db),
            self.get_playback_webhook_local_path_prefix(db),
        )

    def get_plex_path_prefix_sources(self, db: Session) -> tuple[str, str]:
        incoming, local = self.get_plex_path_prefixes(db)
        if not incoming or not local:
            return "none", "none"
        playback_incoming = self.get_playback_webhook_incoming_path_prefix(db)
        playback_local = self.get_playback_webhook_local_path_prefix(db)
        if (
            playback_incoming
            and playback_local
            and incoming == playback_incoming
            and local == playback_local
        ):
            return "playback", "playback"
        if self.is_plex_incoming_path_env_configured() or self.is_plex_local_path_env_configured():
            return "env", "env"
        incoming_db, local_db = self._plex_db_path_prefixes(db)
        if incoming_db and local_db:
            return "db", "db"
        return "none", "none"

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

    def _plex_protect_on_deck_configured(self, db: Session) -> bool:
        if self.is_plex_protect_on_deck_env_configured():
            return bool(settings.plex_protect_on_deck)
        metadata = self._metadata_row(db)
        if metadata and metadata.plex_protect_on_deck is not None:
            return bool(metadata.plex_protect_on_deck)
        return True

    def _plex_protect_active_sessions_configured(self, db: Session) -> bool:
        if self.is_plex_protect_active_sessions_env_configured():
            return bool(settings.plex_protect_active_sessions)
        metadata = self._metadata_row(db)
        if metadata and metadata.plex_protect_active_sessions is not None:
            return bool(metadata.plex_protect_active_sessions)
        return True

    def get_plex_protect_on_deck(self, db: Session) -> bool:
        if not self.get_plex_enabled(db):
            return False
        return self._plex_protect_on_deck_configured(db)

    def get_plex_protect_active_sessions(self, db: Session) -> bool:
        if not self.get_plex_enabled(db):
            return False
        return self._plex_protect_active_sessions_configured(db)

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
        incoming, local = self.get_plex_path_prefixes(db)
        incoming_source, local_source = self.get_plex_path_prefix_sources(db)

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
            "plex_protect_on_deck": self._plex_protect_on_deck_configured(db),
            "plex_protect_on_deck_source": (
                "env"
                if self.is_plex_protect_on_deck_env_configured()
                else ("db" if metadata and metadata.plex_protect_on_deck is not None else "default")
            ),
            "plex_protect_active_sessions": self._plex_protect_active_sessions_configured(db),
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

    def _enforce_plex_url_origin_change(
        self,
        metadata: InstanceMetadata,
        updates: dict[str, Any],
        old_origin: tuple[str, str, int] | None,
        new_origin: tuple[str, str, int] | None,
    ) -> None:
        if old_origin == new_origin:
            return
        if self.is_plex_token_env_configured() and not self.is_plex_url_env_configured():
            msg = "Cannot change Plex URL while PLEX_TOKEN is configured via environment"
            raise PlexSettingsOriginChangeError(msg)
        if "plex_token" not in updates and metadata.plex_token_encrypted:
            metadata.plex_token = None

    def set_plex_settings(self, db: Session, updates: dict[str, Any]) -> InstanceMetadata:
        """Apply only the Plex settings keys present in ``updates``."""
        metadata = self._ensure_metadata(db)
        if "plex_enabled" in updates and not self.is_plex_enabled_env_configured():
            metadata.plex_enabled = updates["plex_enabled"]
        if "plex_url" in updates and not self.is_plex_url_env_configured():
            new_url = self._validate_plex_url(updates["plex_url"])
            old_origin = self._plex_url_origin(metadata.plex_url)
            new_origin = self._plex_url_origin(new_url)
            self._enforce_plex_url_origin_change(metadata, updates, old_origin, new_origin)
            metadata.plex_url = new_url
        if "plex_token" in updates and not self.is_plex_token_env_configured():
            token = updates["plex_token"]
            metadata.plex_token = token if token else None
        if (
            "plex_sync_interval_minutes" in updates
            and not self.is_plex_sync_interval_env_configured()
        ):
            interval = updates["plex_sync_interval_minutes"]
            if interval is not None:
                metadata.plex_sync_interval_minutes = max(5, min(int(interval), 1440))
        if "incoming_path_prefix" in updates and not self.is_plex_incoming_path_env_configured():
            metadata.plex_incoming_path_prefix = self._normalize_optional_prefix(
                updates["incoming_path_prefix"]
            )
        if "local_path_prefix" in updates and not self.is_plex_local_path_env_configured():
            metadata.plex_local_path_prefix = self._normalize_optional_prefix(
                updates["local_path_prefix"]
            )
        if (
            "plex_keep_hot_collections" in updates
            and not self.is_plex_keep_hot_collections_env_configured()
        ):
            metadata.plex_keep_hot_collections = updates["plex_keep_hot_collections"]
        if "plex_keep_hot_labels" in updates and not self.is_plex_keep_hot_labels_env_configured():
            metadata.plex_keep_hot_labels = updates["plex_keep_hot_labels"]
        if (
            "plex_protect_on_deck" in updates
            and not self.is_plex_protect_on_deck_env_configured()
            and updates["plex_protect_on_deck"] is not None
        ):
            metadata.plex_protect_on_deck = updates["plex_protect_on_deck"]
        if (
            "plex_protect_active_sessions" in updates
            and not self.is_plex_protect_active_sessions_env_configured()
            and updates["plex_protect_active_sessions"] is not None
        ):
            metadata.plex_protect_active_sessions = updates["plex_protect_active_sessions"]
        db.commit()
        db.refresh(metadata)
        return metadata

    def clear_plex_token(self, db: Session) -> None:
        metadata = self._ensure_metadata(db)
        metadata.plex_token = None
        db.commit()
        db.refresh(metadata)
