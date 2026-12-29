"""Service for managing instance configuration with database fallback."""

import logging
import secrets
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import InstanceMetadata
from app.services.plex_instance_config import PlexInstanceConfigMixin
from app.utils.env_vars import env_var_is_set, env_var_raw_value, settings_field_explicitly_set

logger = logging.getLogger(__name__)


class InstanceConfigService(PlexInstanceConfigMixin):
    """Manages instance configuration with environment variable priority and database fallback."""

    def get_instance_url(self, db: Session) -> str | None:
        """
        Get the instance URL.

        Priority:
        1. Environment variable FF_INSTANCE_URL
        2. Database value from InstanceMetadata

        Args:
            db: Database session

        Returns:
            Instance URL or None if not configured
        """
        # Priority 1: Environment variable
        if settings.ff_instance_url:
            return settings.ff_instance_url

        # Priority 2: Database
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.instance_url:
            return metadata.instance_url

        return None

    def get_instance_name(self, db: Session) -> str | None:
        """
        Get the instance name.

        Priority:
        1. Environment variable INSTANCE_NAME
        2. Database value from InstanceMetadata

        Args:
            db: Database session

        Returns:
            Instance name or None if not configured
        """
        # Priority 1: Environment variable
        if settings.instance_name:
            return settings.instance_name

        # Priority 2: Database
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.instance_name:
            return metadata.instance_name

        return None

    def set_instance_url(self, db: Session, url: str | None) -> InstanceMetadata:
        """
        Set the instance URL in the database.

        Note: This does NOT override the environment variable if set.
        The environment variable always takes precedence.

        Args:
            db: Database session
            url: Instance URL to set (or None to clear)

        Returns:
            Updated InstanceMetadata object
        """
        metadata = db.query(InstanceMetadata).first()
        if not metadata:
            # This should not happen as InstanceMetadata is created on startup
            # but handle it gracefully
            import uuid

            metadata = InstanceMetadata(instance_uuid=str(uuid.uuid4()))
            db.add(metadata)

        metadata.instance_url = url
        db.commit()
        db.refresh(metadata)

        logger.info(f"Instance URL updated in database: {url}")
        return metadata

    def set_instance_name(self, db: Session, name: str | None) -> InstanceMetadata:
        """
        Set the instance name in the database.

        Note: This does NOT override the environment variable if set.
        The environment variable always takes precedence.

        Args:
            db: Database session
            name: Instance name to set (or None to clear)

        Returns:
            Updated InstanceMetadata object
        """
        metadata = db.query(InstanceMetadata).first()
        if not metadata:
            import uuid

            metadata = InstanceMetadata(instance_uuid=str(uuid.uuid4()))
            db.add(metadata)

        metadata.instance_name = name
        db.commit()
        db.refresh(metadata)

        logger.info(f"Instance name updated in database: {name}")
        return metadata

    def get_smtp_host(self, db: Session) -> str | None:
        if settings.smtp_host:
            return settings.smtp_host
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.smtp_host:
            return metadata.smtp_host
        return None

    def get_smtp_port(self, db: Session) -> int:
        if settings.smtp_host:
            return settings.smtp_port
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.smtp_port is not None:
            return metadata.smtp_port
        return 587

    def get_smtp_user(self, db: Session) -> str | None:
        if settings.smtp_host:
            return settings.smtp_user
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.smtp_user:
            return metadata.smtp_user
        return None

    def get_smtp_password(self, db: Session) -> str | None:
        if settings.smtp_host:
            return settings.smtp_password
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.smtp_password:
            return metadata.smtp_password
        return None

    def get_smtp_sender(self, db: Session) -> str | None:
        if settings.smtp_sender:
            return settings.smtp_sender
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.smtp_sender:
            return metadata.smtp_sender
        return None

    def get_smtp_use_tls(self, db: Session) -> bool:
        if settings.smtp_host:
            return settings.smtp_use_tls
        metadata = db.query(InstanceMetadata).first()
        if metadata and metadata.smtp_use_tls is not None:
            return metadata.smtp_use_tls
        return True

    def set_smtp_config(
        self,
        db: Session,
        smtp_host: str | None,
        smtp_port: int,
        smtp_user: str | None,
        smtp_password: str | None,
        smtp_sender: str | None,
        smtp_use_tls: bool,
    ) -> InstanceMetadata:
        metadata = db.query(InstanceMetadata).first()
        if not metadata:
            import uuid

            metadata = InstanceMetadata(instance_uuid=str(uuid.uuid4()))
            db.add(metadata)

        metadata.smtp_host = smtp_host
        metadata.smtp_port = smtp_port
        metadata.smtp_user = smtp_user
        if smtp_password is not None:
            metadata.smtp_password = smtp_password
        metadata.smtp_sender = smtp_sender
        metadata.smtp_use_tls = smtp_use_tls

        db.commit()
        db.refresh(metadata)
        logger.info("Global SMTP settings updated in database")
        return metadata

    def _metadata_row(self, db: Session) -> InstanceMetadata | None:
        return db.query(InstanceMetadata).first()

    def is_playback_webhook_token_env_configured(self) -> bool:
        if env_var_is_set("PLAYBACK_WEBHOOK_TOKEN"):
            return True
        return settings_field_explicitly_set(settings, "playback_webhook_token") and bool(
            settings.playback_webhook_token
        )

    def _effective_playback_webhook_token_from_settings(self) -> str | None:
        if env_var_is_set("PLAYBACK_WEBHOOK_TOKEN"):
            return env_var_raw_value("PLAYBACK_WEBHOOK_TOKEN")
        if settings_field_explicitly_set(settings, "playback_webhook_token"):
            return settings.playback_webhook_token
        return None

    def is_playback_webhook_incoming_path_prefix_env_configured(self) -> bool:
        if env_var_is_set("PLAYBACK_WEBHOOK_INCOMING_PATH_PREFIX"):
            return True
        return settings_field_explicitly_set(settings, "playback_webhook_incoming_path_prefix")

    def is_playback_webhook_local_path_prefix_env_configured(self) -> bool:
        if env_var_is_set("PLAYBACK_WEBHOOK_LOCAL_PATH_PREFIX"):
            return True
        return settings_field_explicitly_set(settings, "playback_webhook_local_path_prefix")

    def is_playback_webhook_pre_thaw_env_configured(self) -> bool:
        if env_var_is_set("PLAYBACK_WEBHOOK_PRE_THAW_NEXT_EPISODES"):
            return True
        return settings_field_explicitly_set(settings, "playback_webhook_pre_thaw_next_episodes")

    def get_playback_webhook_token(self, db: Session) -> str | None:
        configured = self._effective_playback_webhook_token_from_settings()
        if configured:
            return configured
        metadata = self._metadata_row(db)
        if metadata and metadata.playback_webhook_token:
            return metadata.playback_webhook_token
        return None

    def get_playback_webhook_incoming_path_prefix(self, db: Session) -> str | None:
        if self.is_playback_webhook_incoming_path_prefix_env_configured():
            return settings.playback_webhook_incoming_path_prefix
        metadata = self._metadata_row(db)
        if metadata and metadata.playback_webhook_incoming_path_prefix:
            return metadata.playback_webhook_incoming_path_prefix
        return None

    def get_playback_webhook_local_path_prefix(self, db: Session) -> str | None:
        if self.is_playback_webhook_local_path_prefix_env_configured():
            return settings.playback_webhook_local_path_prefix
        metadata = self._metadata_row(db)
        if metadata and metadata.playback_webhook_local_path_prefix:
            return metadata.playback_webhook_local_path_prefix
        return None

    def get_playback_webhook_pre_thaw_next_episodes(self, db: Session) -> int:
        if self.is_playback_webhook_pre_thaw_env_configured():
            return max(0, min(settings.playback_webhook_pre_thaw_next_episodes, 5))
        metadata = self._metadata_row(db)
        if metadata and metadata.playback_webhook_pre_thaw_next_episodes is not None:
            return max(0, min(metadata.playback_webhook_pre_thaw_next_episodes, 5))
        return 1

    def _playback_prefix_source(self, env_name: str, metadata_value: str | None) -> str:
        field_map = {
            "PLAYBACK_WEBHOOK_INCOMING_PATH_PREFIX": (
                self.is_playback_webhook_incoming_path_prefix_env_configured
            ),
            "PLAYBACK_WEBHOOK_LOCAL_PATH_PREFIX": (
                self.is_playback_webhook_local_path_prefix_env_configured
            ),
        }
        checker = field_map.get(env_name)
        if checker and checker():
            return "env"
        if metadata_value:
            return "db"
        return "none"

    def _playback_pre_thaw_source(self, db: Session, metadata: InstanceMetadata | None) -> str:
        if self.is_playback_webhook_pre_thaw_env_configured():
            return "env"
        if metadata and metadata.playback_webhook_pre_thaw_next_episodes is not None:
            return "db"
        return "default"

    def get_playback_webhook_token_source(self, db: Session) -> str:
        if self.is_playback_webhook_token_env_configured():
            return "env"
        metadata = self._metadata_row(db)
        if (
            metadata
            and metadata.playback_webhook_token_encrypted
            and metadata.playback_webhook_token
        ):
            return "db"
        return "none"

    def get_playback_webhook_settings_info(self, db: Session) -> dict[str, Any]:
        metadata = self._metadata_row(db)
        token_source = self.get_playback_webhook_token_source(db)
        token_configured = token_source in ("env", "db")
        incoming_db = metadata.playback_webhook_incoming_path_prefix if metadata else None
        local_db = metadata.playback_webhook_local_path_prefix if metadata else None

        return {
            "token_configured": token_configured,
            "token_source": token_source,
            "is_token_env_configured": self.is_playback_webhook_token_env_configured(),
            "incoming_path_prefix": self.get_playback_webhook_incoming_path_prefix(db),
            "incoming_path_prefix_source": self._playback_prefix_source(
                "PLAYBACK_WEBHOOK_INCOMING_PATH_PREFIX",
                incoming_db,
            ),
            "local_path_prefix": self.get_playback_webhook_local_path_prefix(db),
            "local_path_prefix_source": self._playback_prefix_source(
                "PLAYBACK_WEBHOOK_LOCAL_PATH_PREFIX",
                local_db,
            ),
            "pre_thaw_next_episodes": self.get_playback_webhook_pre_thaw_next_episodes(db),
            "pre_thaw_next_episodes_source": self._playback_pre_thaw_source(db, metadata),
            "can_edit_token": not self.is_playback_webhook_token_env_configured(),
            "can_edit_incoming_path_prefix": not self.is_playback_webhook_incoming_path_prefix_env_configured(),
            "can_edit_local_path_prefix": not self.is_playback_webhook_local_path_prefix_env_configured(),
            "can_edit_pre_thaw_next_episodes": not self.is_playback_webhook_pre_thaw_env_configured(),
        }

    def _ensure_metadata(self, db: Session) -> InstanceMetadata:
        metadata = self._metadata_row(db)
        if metadata:
            return metadata
        import uuid

        metadata = InstanceMetadata(instance_uuid=str(uuid.uuid4()))
        db.add(metadata)
        db.flush()
        return metadata

    @staticmethod
    def _normalize_optional_prefix(value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            msg = "Value contains invalid null byte"
            raise ValueError(msg)
        stripped = value.strip()
        return stripped if stripped else None

    def set_playback_webhook_settings(
        self,
        db: Session,
        *,
        incoming_path_prefix: str | None,
        local_path_prefix: str | None,
        pre_thaw_next_episodes: int,
    ) -> InstanceMetadata:
        metadata = self._ensure_metadata(db)
        if not self.is_playback_webhook_incoming_path_prefix_env_configured():
            metadata.playback_webhook_incoming_path_prefix = incoming_path_prefix
        if not self.is_playback_webhook_local_path_prefix_env_configured():
            metadata.playback_webhook_local_path_prefix = local_path_prefix
        if not self.is_playback_webhook_pre_thaw_env_configured():
            metadata.playback_webhook_pre_thaw_next_episodes = max(
                0, min(pre_thaw_next_episodes, 5)
            )
        db.commit()
        db.refresh(metadata)
        logger.info("Playback webhook settings updated in database")
        return metadata

    def rotate_playback_webhook_token(self, db: Session) -> str:
        plaintext = secrets.token_urlsafe(32)
        metadata = self._ensure_metadata(db)
        metadata.playback_webhook_token = plaintext
        db.commit()
        db.refresh(metadata)
        logger.info("Playback webhook token rotated in database")
        return plaintext

    def clear_playback_webhook_token(self, db: Session) -> None:
        metadata = self._ensure_metadata(db)
        metadata.playback_webhook_token = None
        db.commit()
        db.refresh(metadata)
        logger.info("Playback webhook token cleared from database")

    def get_config_info(self, db: Session) -> dict:
        """
        Get information about where configuration values are coming from.

        Args:
            db: Database session

        Returns:
            Dictionary with configuration info
        """
        metadata = db.query(InstanceMetadata).first()

        return {
            "instance_url": {
                "value": self.get_instance_url(db),
                "source": (
                    "environment"
                    if settings.ff_instance_url
                    else "database" if metadata and metadata.instance_url else "not_set"
                ),
                "env_value": settings.ff_instance_url,
                "db_value": metadata.instance_url if metadata else None,
                "can_edit": not bool(settings.ff_instance_url),  # Can only edit if not set in env
            },
            "instance_name": {
                "value": self.get_instance_name(db),
                "source": (
                    "environment"
                    if settings.instance_name
                    else "database" if metadata and metadata.instance_name else "not_set"
                ),
                "env_value": settings.instance_name,
                "db_value": metadata.instance_name if metadata else None,
                "can_edit": not bool(settings.instance_name),  # Can only edit if not set in env
            },
            "smtp": {
                "smtp_host": {
                    "value": self.get_smtp_host(db),
                    "source": (
                        "environment"
                        if settings.smtp_host
                        else "database" if metadata and metadata.smtp_host else "not_set"
                    ),
                    "env_value": settings.smtp_host,
                    "db_value": metadata.smtp_host if metadata else None,
                    "can_edit": not bool(settings.smtp_host),
                },
                "smtp_port": {
                    "value": self.get_smtp_port(db),
                    "source": (
                        "environment"
                        if settings.smtp_host
                        else (
                            "database" if metadata and metadata.smtp_port is not None else "not_set"
                        )
                    ),
                    "env_value": settings.smtp_port,
                    "db_value": metadata.smtp_port if metadata else None,
                    "can_edit": not bool(settings.smtp_host),
                },
                "smtp_user": {
                    "value": self.get_smtp_user(db),
                    "source": (
                        "environment"
                        if settings.smtp_host
                        else "database" if metadata and metadata.smtp_user else "not_set"
                    ),
                    "env_value": settings.smtp_user,
                    "db_value": metadata.smtp_user if metadata else None,
                    "can_edit": not bool(settings.smtp_host),
                },
                "smtp_sender": {
                    "value": self.get_smtp_sender(db),
                    "source": (
                        "environment"
                        if settings.smtp_sender
                        else "database" if metadata and metadata.smtp_sender else "not_set"
                    ),
                    "env_value": settings.smtp_sender,
                    "db_value": metadata.smtp_sender if metadata else None,
                    "can_edit": not bool(settings.smtp_sender),
                },
                "smtp_use_tls": {
                    "value": self.get_smtp_use_tls(db),
                    "source": (
                        "environment"
                        if settings.smtp_host
                        else (
                            "database"
                            if metadata and metadata.smtp_use_tls is not None
                            else "not_set"
                        )
                    ),
                    "env_value": settings.smtp_use_tls,
                    "db_value": metadata.smtp_use_tls if metadata else None,
                    "can_edit": not bool(settings.smtp_host),
                },
                "is_env_configured": bool(settings.smtp_host),
            },
            "playback_webhook": self.get_playback_webhook_settings_info(db),
            "plex": self.get_plex_settings_info(db),
        }


instance_config_service = InstanceConfigService()
