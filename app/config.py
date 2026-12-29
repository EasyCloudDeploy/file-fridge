"""Application configuration."""

import logging
import sys
from pathlib import Path

from pydantic import computed_field, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings.

    All settings can be overridden via environment variables.
    Environment variable names are case-insensitive.
    """

    # Database - just the file path, SQLite protocol is added automatically
    # Override via DATABASE_PATH environment variable
    database_path: str = "./data/file_fridge.db"

    @computed_field
    @property
    def database_url(self) -> str:
        """Convert database path to SQLite URL format."""
        # Already a full URL (for backward compatibility)
        if self.database_path.startswith("sqlite:///"):
            return self.database_path

        # Convert file path to SQLite URL
        # Relative paths: ./data/file.db -> sqlite:///./data/file.db
        # Absolute paths: /abs/path/file.db -> sqlite:////abs/path/file.db
        if self.database_path.startswith("/"):
            # Absolute path needs four slashes
            return f"sqlite:///{self.database_path}"
        # Relative path needs three slashes
        return f"sqlite:///{self.database_path}"

    # Allow atime over network mounts
    # Override via ALLOW_ATIME_OVER_NETWORK_MOUNTS environment variable
    allow_atime_over_network_mounts: bool = False

    # Application
    # Override via LOG_LEVEL environment variable
    log_level: str = "INFO"

    # Optional file path for logging
    # Override via LOG_FILE_PATH environment variable
    log_file_path: str | None = None

    # Override via MAX_FILE_SIZE_MB environment variable
    max_file_size_mb: int = 10240

    # Override via DEFAULT_CHECK_INTERVAL environment variable
    default_check_interval: int = 3600

    # Path prefix translation for containerized environments
    # Override via CONTAINER_PATH_PREFIX environment variable
    # This is the path prefix as seen inside the container (e.g., "/data")
    container_path_prefix: str | None = None

    # Override via HOST_PATH_PREFIX environment variable
    # This is the path prefix as seen on the host (e.g., "/mnt/data")
    # Used when creating symlinks to ensure they work from the host perspective
    host_path_prefix: str | None = None

    # UI
    # Override via APP_NAME environment variable
    app_name: str = "File Fridge"

    # Friendly name for this instance (e.g., "Homelab-Server-1")
    # Override via INSTANCE_NAME environment variable
    instance_name: str | None = None

    # Override via APP_VERSION environment variable
    # If not set, will read from VERSION file if it exists
    app_version: str = "0.0.0"

    # Statistics retention period in days
    # Override via STATS_RETENTION_DAYS environment variable
    # FileRecord entries older than this will be automatically deleted
    stats_retention_days: int = 30

    # Remote Transfers
    # Timeout (in seconds) for establishing a connection to a remote instance
    # Override via REMOTE_TRANSFER_CONNECT_TIMEOUT environment variable
    remote_transfer_connect_timeout: float = 15.0

    # Timeout (in seconds) for reading a response from a remote instance
    # This applies to verification steps, which can be slow
    # Override via REMOTE_TRANSFER_READ_TIMEOUT environment variable
    remote_transfer_read_timeout: float = 300.0

    # Timeout (in seconds) for sending a chunk of data to a remote instance
    # Set higher for slow upload connections
    # Override via REMOTE_TRANSFER_WRITE_TIMEOUT environment variable
    remote_transfer_write_timeout: float = 300.0

    # Timeout (in seconds) for acquiring a connection from the HTTP pool
    # Override via REMOTE_TRANSFER_POOL_TIMEOUT environment variable
    remote_transfer_pool_timeout: float = 60.0

    # Maximum number of remote transfer jobs to run at once.
    # Override via REMOTE_TRANSFER_MAX_CONCURRENT environment variable
    remote_transfer_max_concurrent: int = 2

    # P2P private-network defaults.
    # Override via P2P_LISTEN_HOST (default binds all interfaces; restrict via firewall for LAN-only use).
    p2p_listen_host: str = "0.0.0.0"
    # Override via P2P_LISTEN_PORT.
    p2p_listen_port: int = 9119

    ff_instance_url: str | None = None

    # SMTP Server Settings (override via SMTP_HOST, SMTP_PORT, etc.)
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_sender: str | None = None
    smtp_use_tls: bool = True

    # Security settings for remote connections
    # Override via SIGNATURE_TIMESTAMP_TOLERANCE environment variable
    # Maximum age of signed requests in seconds (default 5 minutes)
    signature_timestamp_tolerance: int = 300

    # Override via REQUIRE_FINGERPRINT_VERIFICATION environment variable
    # Require manual fingerprint verification before trusting connections
    require_fingerprint_verification: bool = True

    # Authentication
    # Override via SECRET_KEY environment variable
    # Secret key for JWT signing - required for production
    # IMPORTANT: This must be set for application to start
    secret_key: str | None = None

    # Encryption key file path for sensitive data (SMTP passwords, etc.)
    # Override via ENCRYPTION_KEY_FILE environment variable
    encryption_key_file: str = "./data/encryption.key"

    # Override via ACCESS_TOKEN_EXPIRE_DAYS environment variable
    # Default token expiration in days
    access_token_expire_days: int = 30

    # JWT algorithm (HS256 is HMAC with SHA-256)
    algorithm: str = "HS256"

    # Plex / Tautulli playback webhooks (immediate thaw on play)
    # Override via PLAYBACK_WEBHOOK_TOKEN — shared secret for query/header auth (Plex cannot set headers)
    playback_webhook_token: str | None = None

    # Map paths in webhook payloads to local filesystem paths (e.g. Tautulli container mount vs host)
    # Override via PLAYBACK_WEBHOOK_INCOMING_PATH_PREFIX / PLAYBACK_WEBHOOK_LOCAL_PATH_PREFIX
    playback_webhook_incoming_path_prefix: str | None = None
    playback_webhook_local_path_prefix: str | None = None

    # Episodes: queue thaw for the next N files in the same season folder (0 disables, max 5 enforced in code)
    # Override via PLAYBACK_WEBHOOK_PRE_THAW_NEXT_EPISODES
    playback_webhook_pre_thaw_next_episodes: int = 1

    # Background thaw worker pool (playback webhooks)
    playback_webhook_max_workers: int = 4
    playback_webhook_max_pending: int = 128

    # Maximum request body size for webhook payloads (bytes)
    playback_webhook_max_body_bytes: int = 262_144

    # Minimum free bytes to keep on hot storage when thawing files during scans (default 1 GiB)
    # Override via HOT_THAW_DISK_SAFETY_RESERVE_BYTES
    hot_thaw_disk_safety_reserve_bytes: int = 1024 * 1024 * 1024

    # Optional Plex Media Server API sync (disabled by default)
    plex_enabled: bool = False
    plex_url: str | None = None
    plex_token: str | None = None
    plex_sync_interval_minutes: int = 60
    plex_incoming_path_prefix: str | None = None
    plex_local_path_prefix: str | None = None
    plex_keep_hot_collections: str | None = None
    plex_keep_hot_labels: str | None = None
    plex_protect_on_deck: bool = True
    plex_protect_active_sessions: bool = True

    @model_validator(mode="after")
    def read_version_file(self):
        """Read version from VERSION file if app_version is still default and file exists."""
        version_file = Path("VERSION")
        if self.app_version == "0.0.0" and version_file.exists():
            try:
                with version_file.open("r") as f:
                    self.app_version = f.read().strip()
            except Exception as e:
                logger.exception("Error reading VERSION file", exc_info=e)
        return self

    @model_validator(mode="after")
    def validate_secret_key(self):
        """Validate that SECRET_KEY is set."""
        if not self.secret_key or self.secret_key.strip() == "":
            print("\nERROR: SECRET_KEY environment variable is required but not set.")  # noqa: T201
            print("\nThe File Fridge application requires a SECRET_KEY to start.")  # noqa: T201
            print("This key is used for authentication and session security.")  # noqa: T201
            print(  # noqa: T201
                "\nPlease set the SECRET_KEY environment variable before starting the application:"
            )
            print("  - Export: export SECRET_KEY='your-secret-key-here'")  # noqa: T201
            print("  - Docker: -e SECRET_KEY='your-secret-key-here'")  # noqa: T201
            print("  - .env file: SECRET_KEY=your-secret-key-here")  # noqa: T201
            print("\nFor example:")  # noqa: T201
            print("  export SECRET_KEY='$(openssl rand -hex 32)'")  # noqa: T201
            print("  or use a UUID: export SECRET_KEY='$(uuidgen)'")  # noqa: T201
            sys.exit(1)
        return self

    @model_validator(mode="after")
    def validate_encryption_key_file(self):
        """Validate encryption key file. Downgraded to warning as keys move to DB."""
        key_path = Path(self.encryption_key_file)

        if not key_path.exists():
            logger.warning(
                f"Legacy encryption key file not found at {key_path}. "
                "The application will use database-stored encryption keys. "
                "If this is a first-time setup, a new key will be generated in the database."
            )
            return self

        if not key_path.is_file():
            logger.warning(f"Encryption key path exists but is not a file: {key_path}")
            return self

        try:
            with key_path.open("r"):
                pass
        except PermissionError:
            logger.warning(f"Cannot read encryption key file at {key_path} due to permissions.")
            return self

        if sys.platform != "win32":
            import stat

            mode = key_path.stat().st_mode
            file_perms = stat.S_IMODE(mode)

            expected_perms = 0o600
            if file_perms & ~expected_perms:
                logger.warning(
                    f"Encryption key file {key_path} has permissive permissions: {oct(file_perms)}. "
                    f"Expected {oct(expected_perms)} for security."
                )

        return self

    class Config:
        env_file = ".env"
        case_sensitive = False


settings = Settings()


def translate_path_for_symlink(container_path: str) -> str:
    """
    Translate a container path to a host path for symlink creation.

    This is needed when running in Docker: symlinks must point to paths
    as they appear on the host system, not as they appear in the container.

    Example:
        Container sees: /data/cold_storage/file.txt
        Host sees: /mnt/data/cold_storage/file.txt

        container_path_prefix = "/data"
        host_path_prefix = "/mnt/data"

        Result: /mnt/data/cold_storage/file.txt

    Args:
        container_path: Path as seen inside the container

    Returns:
        Path as it should appear on the host (for symlinks)
    """
    # If no translation configured, return as-is
    if not settings.container_path_prefix or not settings.host_path_prefix:
        return container_path

    # Normalize prefixes (remove trailing slashes)
    container_prefix = settings.container_path_prefix.rstrip("/")
    host_prefix = settings.host_path_prefix.rstrip("/")

    # If path starts with container prefix, replace with host prefix
    if container_path.startswith(container_prefix):
        # Replace the prefix
        relative_path = container_path[len(container_prefix) :]
        return host_prefix + relative_path

    # Path doesn't match container prefix, return as-is
    return container_path
