"""Pydantic schemas for API validation."""

import re
from datetime import datetime
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    HttpUrl,
    StrictInt,
    TypeAdapter,
    validator,
)

from app.models import (
    ColdStorageBackendType,
    CriterionType,
    DispatchStatus,
    EncryptionStatus,
    FileStatus,
    NotificationLevel,
    NotifierType,
    OperationType,
    Operator,
    P2PPeerStatus,
    ScanStatus,
    StorageType,
    TagRuleCriterionType,
)


class CriteriaBase(BaseModel):
    """Base criteria schema."""

    criterion_type: CriterionType
    operator: Operator
    value: str
    enabled: bool = True


class CriteriaCreate(CriteriaBase):
    """Schema for creating criteria."""


class CriteriaUpdate(BaseModel):
    """Schema for updating criteria."""

    criterion_type: CriterionType | None = None
    operator: Operator | None = None
    value: str | None = None
    enabled: bool | None = None


class Criteria(CriteriaBase):
    """Schema for criteria response."""

    id: int
    path_id: int
    created_at: datetime

    class Config:
        from_attributes = True


class ColdStorageLocationBase(BaseModel):
    """Base cold storage location schema."""

    name: str = Field(..., min_length=1, max_length=255)
    path: str = Field(..., min_length=1)
    backend_type: ColdStorageBackendType = Field(
        ColdStorageBackendType.LOCAL, description="Backend provider for this storage location"
    )
    operation_mode: OperationType = Field(
        OperationType.MOVE, description="Operation mode used when freezing files to this location"
    )
    backend_config: dict | None = Field(
        None, description="Backend-specific configuration. Secrets are stored encrypted."
    )
    caution_threshold_percent: int = Field(
        20, ge=0, le=100, description="Warn at this % free space"
    )
    critical_threshold_percent: int = Field(
        10, ge=0, le=100, description="Critical at this % free space"
    )
    is_encrypted: bool = Field(
        False, description="Whether files in this location should be encrypted"
    )
    allow_offline: bool = Field(
        False,
        description=(
            "If true, expected disconnects are allowed for this location "
            "(for example, ejected long-term removable drives)"
        ),
    )
    paused: bool = Field(
        False,
        description="If true, no new files will be routed to this location",
    )

    @validator("critical_threshold_percent")
    def validate_critical_less_than_caution(cls, v, values):
        """Ensure critical threshold < caution threshold."""
        if "caution_threshold_percent" in values and v >= values["caution_threshold_percent"]:
            msg = "critical_threshold_percent must be less than caution_threshold_percent"
            raise ValueError(msg)
        return v


class ColdStorageLocationCreate(ColdStorageLocationBase):
    """Schema for creating cold storage location."""


class ColdStorageLocationUpdate(BaseModel):
    """Schema for updating cold storage location."""

    name: str | None = Field(None, min_length=1, max_length=255)
    path: str | None = Field(None, min_length=1)
    backend_type: ColdStorageBackendType | None = None
    operation_mode: OperationType | None = None
    backend_config: dict | None = None
    caution_threshold_percent: int | None = Field(None, ge=0, le=100)
    critical_threshold_percent: int | None = Field(None, ge=0, le=100)
    is_encrypted: bool | None = None
    allow_offline: bool | None = None
    paused: bool | None = None


class FilterCriteria(BaseModel):
    """Schema for filtering file inventory."""

    path_id: int | None = None
    storage_type: StorageType | None = None
    file_status: str | None = None
    search: str | None = None
    extension: str | None = None
    mime_type: str | None = None
    has_checksum: bool | None = None
    tag_id_list: list[int] | None = None
    is_pinned: bool | None = None
    min_size: int | None = None
    max_size: int | None = None
    min_mtime: datetime | None = None
    max_mtime: datetime | None = None
    storage_location_id: int | None = None
    remote_peer_id: int | None = None
    remote_only: bool | None = None
    local_only: bool | None = None


class ColdStorageLocation(ColdStorageLocationBase):
    """Schema for cold storage location response."""

    id: int
    backend_status: dict | None = None
    backend_capabilities: dict | None = None
    local_drive_identifier: str | None = None
    local_drive_label: str | None = None
    local_drive_mount_path: str | None = None
    local_drive_is_removable: bool = False
    local_drive_is_connected: bool = True
    local_drive_last_seen_at: datetime | None = None
    allow_offline: bool = False
    encryption_status: EncryptionStatus
    permissions_error: str | None = None
    created_at: datetime
    updated_at: datetime | None = None

    class Config:
        from_attributes = True


class ColdStorageLocationWithStats(ColdStorageLocation):
    """Schema for cold storage location with path count."""

    path_count: int


class MonitoredPathBase(BaseModel):
    """Base monitored path schema."""

    name: str = Field(..., min_length=1, max_length=255)
    source_path: str = Field(..., min_length=1)
    operation_type: OperationType = OperationType.MOVE
    check_interval_seconds: int = Field(..., ge=60)  # Minimum 1 minute
    enabled: bool = True
    prevent_indexing: bool = (
        True  # Create .noindex file to prevent macOS Spotlight from corrupting timestamps
    )
    max_concurrent_migrations: int = Field(
        3, ge=1, description="Maximum number of concurrent file migrations"
    )
    error_message: str | None = None  # Error state message
    last_scan_at: datetime | None = None  # When the last scan finished
    last_scan_status: ScanStatus | None = None  # Status of the last scan


class MonitoredPathCreate(MonitoredPathBase):
    """Schema for creating monitored path."""

    storage_location_ids: list[int] = Field(
        ..., min_items=1, description="List of cold storage location IDs (at least one required)"
    )


class MonitoredPathUpdate(BaseModel):
    """Schema for updating monitored path."""

    name: str | None = Field(None, min_length=1, max_length=255)
    source_path: str | None = Field(None, min_length=1)
    operation_type: OperationType | None = None
    check_interval_seconds: int | None = Field(None, ge=60)
    enabled: bool | None = None
    prevent_indexing: bool | None = None
    max_concurrent_migrations: int | None = Field(None, ge=1)
    storage_location_ids: list[int] | None = Field(
        None, min_items=1, description="List of cold storage location IDs"
    )


class MonitoredPath(MonitoredPathBase):
    """Schema for monitored path response."""

    id: int
    permissions_error: str | None = None  # Set when read/write permissions are denied
    created_at: datetime
    updated_at: datetime | None = None
    criteria: list[Criteria] = []
    file_inventory: list["FileInventory"] = []
    storage_locations: list[ColdStorageLocation] = []

    class Config:
        from_attributes = True


class MonitoredPathSummary(MonitoredPathBase):
    """Schema for monitored path summary response."""

    id: int
    permissions_error: str | None = None  # Set when read/write permissions are denied
    created_at: datetime
    updated_at: datetime | None = None
    file_count: int
    hot_file_count: int
    cold_file_count: int
    is_path_present: bool | None = None
    storage_locations: list[ColdStorageLocation] = []

    class Config:
        from_attributes = True


class PathScanErrors(BaseModel):
    """Schema for path scan errors response (lazy-loaded)."""

    path_id: int
    path_name: str
    last_scan_at: datetime | None = None
    last_scan_status: ScanStatus | None = None
    last_scan_error_log: str | None = None

    class Config:
        from_attributes = True


class FileRecordBase(BaseModel):
    """Base file record schema."""

    original_path: str
    cold_storage_path: str
    file_size: int
    operation_type: OperationType
    criteria_matched: str | None = None


class FileRecord(FileRecordBase):
    """Schema for file record response."""

    id: int
    path_id: int
    moved_at: datetime

    class Config:
        from_attributes = True


class FileInventoryBase(BaseModel):
    """Base file inventory schema."""

    file_path: str
    storage_type: StorageType
    file_size: int
    file_mtime: datetime
    file_atime: datetime | None = None
    file_ctime: datetime | None = None
    last_played_at: datetime | None = None
    plex_added_at: datetime | None = None
    plex_view_count: int | None = None
    plex_on_deck: bool = False
    plex_keep_hot: bool = False
    checksum: str | None = None
    file_extension: str | None = None
    mime_type: str | None = None
    status: FileStatus = FileStatus.ACTIVE
    is_encrypted: bool = False
    is_shareable: bool = True


class FileInventoryCreate(FileInventoryBase):
    """Schema for creating file inventory entry."""

    path_id: int


class FileInventoryUpdate(BaseModel):
    """Schema for updating file inventory entry."""

    file_size: int | None = None
    file_mtime: datetime | None = None
    file_atime: datetime | None = None
    file_ctime: datetime | None = None
    last_played_at: datetime | None = None
    checksum: str | None = None
    file_extension: str | None = None
    mime_type: str | None = None
    status: FileStatus | None = None


class FileInventory(FileInventoryBase):
    """Schema for file inventory response."""

    id: int
    path_id: int
    last_seen: datetime
    created_at: datetime
    tags: list["FileTagResponse"] = []
    is_remote: bool = False
    remote_peer_id: int | None = None
    remote_peer_name: str | None = None

    class Config:
        from_attributes = True


class FileMoveRequest(BaseModel):
    """Schema for on-demand file move."""

    source_path: str
    destination_path: str
    operation_type: OperationType = OperationType.MOVE


class FileRelocateRequest(BaseModel):
    """Schema for relocating a file between cold storage locations."""

    target_storage_location_id: int = Field(
        ..., description="ID of the target cold storage location"
    )


class Statistics(BaseModel):
    """Schema for statistics response."""

    total_files_moved: int
    total_size_moved: int
    total_files_hot: int
    total_files_cold: int
    files_by_path: dict
    recent_activity: list[FileRecord]


class FileInventoryStats(BaseModel):
    """Schema for file inventory statistics."""

    total_files_hot: int
    total_files_cold: int
    total_size_hot: int
    total_size_cold: int
    files_by_path: dict
    storage_distribution: dict


class DetailedStatistics(BaseModel):
    """Comprehensive statistics with detailed metrics and trends."""

    # Capacity metrics
    total_files_moved: int
    total_size_moved: int
    total_files_hot: int
    total_files_cold: int
    total_size_hot: int
    total_size_cold: int
    space_saved: int  # Space freed from hot storage
    average_file_size: int

    # Performance metrics
    files_moved_last_24h: int
    files_moved_last_7d: int
    size_moved_last_24h: int
    size_moved_last_7d: int
    average_files_per_day: float
    average_size_per_day: float

    # Operational metrics
    total_paths: int
    active_paths: int
    total_criteria: int
    pinned_files: int

    # Trend data (last 30 days by default)
    daily_activity: list  # List of {date, files_moved, size_moved}
    storage_trend: list  # List of {date, hot_storage, cold_storage}

    # Path-specific metrics
    top_paths_by_files: list  # Top 5 paths by file count
    top_paths_by_size: list  # Top 5 paths by size


class ScanResult(BaseModel):
    """Schema for scan result."""

    path_id: int
    files_found: int
    files_moved: int
    errors: list[str] = []


class StorageStats(BaseModel):
    """Schema for storage volume statistics."""

    path: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    app_used_bytes: int | None = None
    error: str | None = None


class PaginatedFileInventory(BaseModel):
    """Paginated file inventory response."""

    items: list["FileInventory"]
    total: int
    page: int
    page_size: int
    total_pages: int
    has_next: bool
    has_prev: bool


def validate_hex_color(value: str | None) -> str | None:
    """Validate that the string is a valid hex color code to prevent XSS."""
    if value is None:
        return value
    if not re.fullmatch(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", value):
        msg = "Invalid hex color format"
        raise ValueError(msg)
    return value


class TagCreate(BaseModel):
    """Schema for creating a new tag."""

    name: str
    description: str | None = None
    color: str | None = None

    @validator("color")
    def _validate_color(cls, v):
        return validate_hex_color(v)


class TagUpdate(BaseModel):
    """Schema for updating a tag."""

    name: str | None = None
    description: str | None = None
    color: str | None = None

    @validator("color")
    def _validate_color(cls, v):
        return validate_hex_color(v)


class Tag(BaseModel):
    """Schema for tag response."""

    id: int
    name: str
    description: str | None = None
    color: str | None = None
    created_at: datetime

    class Config:
        from_attributes = True


class TagWithCount(Tag):
    """Schema for tag response with file count."""

    file_count: int = 0


class FileTagCreate(BaseModel):
    """Schema for adding a tag to a file."""

    tag_id: int
    tagged_by: str | None = None


class FileTagResponse(BaseModel):
    """Schema for file tag response."""

    id: int
    file_id: int
    tag: Tag
    tagged_at: datetime
    tagged_by: str | None = None

    class Config:
        from_attributes = True


class TagRuleCreate(BaseModel):
    """Schema for creating a tag rule."""

    tag_id: int
    criterion_type: TagRuleCriterionType
    operator: Operator
    value: str
    enabled: bool = True
    priority: int = 0


class TagRuleUpdate(BaseModel):
    """Schema for updating a tag rule."""

    criterion_type: TagRuleCriterionType | None = None
    operator: Operator | None = None
    value: str | None = None
    enabled: bool | None = None
    priority: int | None = None


class TagRule(BaseModel):
    """Schema for tag rule response."""

    id: int
    tag_id: int
    tag: Tag
    criterion_type: TagRuleCriterionType
    operator: Operator
    value: str
    enabled: bool
    priority: int
    created_at: datetime
    updated_at: datetime | None = None

    class Config:
        from_attributes = True


# Notification System Schemas


class NotifierBase(BaseModel):
    """Base notifier schema."""

    name: str = Field(
        ..., min_length=1, max_length=255, description="Human-readable name for this notifier"
    )
    type: NotifierType = Field(..., description="Type of notifier (EMAIL or GENERIC_WEBHOOK)")
    address: str = Field(..., min_length=1, description="Email address or webhook URL")
    enabled: bool = Field(True, description="Whether this notifier is active")
    subscribed_events: list[str] = Field(
        default_factory=list,
        description="List of event types to subscribe to (SCAN_COMPLETED, PATH_CREATED, etc.)",
    )

    # SMTP settings (required for email notifiers, ignored for webhooks)
    smtp_host: str | None = Field(
        None, description="SMTP server hostname (required for EMAIL type)"
    )
    smtp_port: int | None = Field(587, description="SMTP server port (default: 587)")
    smtp_user: str | None = Field(None, description="SMTP username for authentication")
    smtp_password: str | None = Field(None, description="SMTP password for authentication")
    smtp_sender: str | None = Field(
        None, description="From address for emails (required for EMAIL type)"
    )
    smtp_use_tls: bool | None = Field(True, description="Use TLS encryption (default: True)")

    @validator("address")
    @classmethod
    def validate_address(cls, v, values):
        """Validate address based on notifier type."""
        notifier_type = values.get("type")
        if notifier_type == NotifierType.EMAIL:
            try:
                TypeAdapter(EmailStr).validate_python(v)
            except Exception as e:
                raise ValueError(f"Invalid email address: {e}") from e
        elif notifier_type == NotifierType.GENERIC_WEBHOOK:
            try:
                url = HttpUrl(v)
                if url.scheme != "https":
                    msg = "Webhook URLs must use HTTPS for security"
                    raise ValueError(msg)
            except Exception as e:
                if (
                    isinstance(e, ValueError)
                    and str(e) == "Webhook URLs must use HTTPS for security"
                ):
                    raise
                raise ValueError(f"Invalid webhook URL: {e}") from e
        return v

    @validator("subscribed_events")
    @classmethod
    def validate_event_types(cls, v):
        """Ensure all subscribed events are valid event types."""
        from app.services.notification_events import NotificationEventType

        valid_events = {e.value for e in NotificationEventType}
        invalid = set(v) - valid_events
        if invalid:
            raise ValueError(
                f"Invalid event types: {invalid}. Valid events: {', '.join(sorted(valid_events))}"
            )
        return v


class NotifierCreate(NotifierBase):
    """Schema for creating a notifier."""

    @validator("smtp_sender")
    @classmethod
    def validate_smtp_sender_format(cls, v, values):
        """Validate smtp_sender is a valid email address."""
        if v and values.get("type") == NotifierType.EMAIL:
            try:
                TypeAdapter(EmailStr).validate_python(v)
            except Exception as e:
                raise ValueError(f"Invalid sender email address: {e}") from e
        return v


class NotifierUpdate(BaseModel):
    """Schema for updating a notifier."""

    name: str | None = Field(None, min_length=1, max_length=255)
    type: NotifierType | None = None
    address: str | None = Field(None, min_length=1)
    enabled: bool | None = None
    subscribed_events: list[str] | None = None

    # SMTP settings (optional for updates)
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_sender: str | None = None
    smtp_use_tls: bool | None = None

    @validator("subscribed_events")
    @classmethod
    def validate_event_types(cls, v):
        """Ensure all subscribed events are valid event types."""
        if v is None:
            return v

        from app.services.notification_events import NotificationEventType

        valid_events = {e.value for e in NotificationEventType}
        invalid = set(v) - valid_events
        if invalid:
            raise ValueError(
                f"Invalid event types: {invalid}. Valid events: {', '.join(sorted(valid_events))}"
            )
        return v


class Notifier(NotifierBase):
    """Schema for notifier response."""

    id: int
    created_at: datetime
    updated_at: datetime | None = None

    class Config:
        from_attributes = True


class NotificationBase(BaseModel):
    """Base notification schema."""

    level: NotificationLevel
    message: str = Field(..., min_length=1)


class NotificationCreate(NotificationBase):
    """Schema for creating a notification."""


class Notification(NotificationBase):
    """Schema for notification response."""

    id: int
    created_at: datetime

    class Config:
        from_attributes = True


class NotificationDispatch(BaseModel):
    """Schema for notification dispatch log."""

    id: int
    notification_id: int
    notifier_id: int
    status: DispatchStatus
    details: str | None = None
    timestamp: datetime

    class Config:
        from_attributes = True


class NotificationWithDispatches(Notification):
    """Schema for notification with dispatch history."""

    dispatches: list[NotificationDispatch] = []

    class Config:
        from_attributes = True


class TestNotifierResponse(BaseModel):
    """Schema for test notifier response."""

    success: bool
    message: str
    notifier_name: str


# Bulk Operations Schemas


class BulkFileActionRequest(BaseModel):
    """Request for bulk file operations (thaw, pin, unpin)."""

    file_ids: list[int] = Field(..., min_length=1, description="List of file inventory IDs")


class BulkFreezeRequest(BaseModel):
    """Request for bulk freeze operation."""

    file_ids: list[int] = Field(..., min_length=1, description="List of file inventory IDs")
    storage_location_id: int = Field(..., description="Target cold storage location ID")
    pin: bool = Field(False, description="Pin files after freezing")


class BulkRelocateRequest(BaseModel):
    """Request for bulk relocate operation."""

    file_ids: list[int] = Field(..., min_length=1, description="List of file inventory IDs")
    target_storage_location_id: int = Field(..., description="Target cold storage location ID")


class ShareToggleRequest(BaseModel):
    """Request for toggling file shareability."""

    is_shareable: bool = Field(..., description="Whether the file should be shareable to peers")


class BulkShareToggleRequest(BaseModel):
    """Request for bulk shareability updates."""

    file_ids: list[int] = Field(..., min_length=1, description="List of file inventory IDs")
    is_shareable: bool = Field(..., description="Whether files should be shareable to peers")


class BulkTagRequest(BaseModel):
    """Request for bulk tag operations."""

    file_ids: list[int] = Field(..., min_length=1, description="List of file inventory IDs")
    tag_id: int = Field(..., description="Tag ID to add or remove")


class BulkActionResult(BaseModel):
    """Result for a single file in bulk operation."""

    file_id: int
    success: bool
    message: str | None = None


class PlaybackWebhookResponse(BaseModel):
    """Response for Plex/Tautulli playback webhooks."""

    status: str = Field(..., description="Processing status (accepted)")
    ignored: bool = Field(
        default=False, description="True when the event was ignored (non-play/resume)"
    )
    message: str = Field(..., description="Human-readable result summary")
    queued: list[str] = Field(default_factory=list, description="Cold paths queued for thaw")
    duplicates: list[str] = Field(
        default_factory=list, description="Paths skipped because a thaw was already in flight"
    )
    skipped: list[str] = Field(
        default_factory=list, description="Paths or lookups skipped (already hot, unresolved, etc.)"
    )
    dropped: list[str] = Field(
        default_factory=list,
        description="Paths not queued because the background worker pool is at capacity",
    )


class BulkActionResponse(BaseModel):
    """Response for bulk operations."""

    total: int
    successful: int
    failed: int
    results: list[BulkActionResult]


# Authentication Schemas


class UserCreate(BaseModel):
    """Schema for creating a new user."""

    username: str = Field(..., min_length=3, max_length=50, description="Username")
    password: str = Field(..., min_length=8, description="Password (minimum 8 characters)")


class UserLogin(BaseModel):
    """Schema for user login."""

    username: str = Field(..., description="Username")
    password: str = Field(..., description="Password")


class UserOut(BaseModel):
    """Schema for user response."""

    id: int
    username: str
    is_active: bool
    roles: list[str]
    created_at: datetime

    class Config:
        from_attributes = True


class Token(BaseModel):
    """JWT token response."""

    access_token: str = Field(..., description="JWT access token")
    token_type: str = Field(default="bearer", description="Token type")


class TokenCreate(BaseModel):
    """Schema for creating a manual API token."""

    expires_days: int | None = Field(
        None, description="Token expiration in days (None = default, 0 = no expiration)"
    )


class AuthCheckResponse(BaseModel):
    """Response for authentication status check."""

    setup_required: bool = Field(..., description="Whether initial setup is required")
    user_count: int = Field(..., description="Number of users in the system")


class PasswordChange(BaseModel):
    """Schema for password change request."""

    old_password: str = Field(..., min_length=1, description="Current password")
    new_password: str = Field(..., min_length=8, description="New password (minimum 8 characters)")


class PskExportRequest(BaseModel):
    """Request for exporting P2P PSK (requires password)."""

    password: str = Field(..., min_length=1, description="Account password")


# ========================================
# P2P Schemas
# ========================================


class P2PNetworkConfigBase(BaseModel):
    network_name: str = Field("File Fridge P2P", min_length=1, max_length=255)
    listen_host: str = Field("0.0.0.0", min_length=1, max_length=255)
    listen_port: int = Field(9119, ge=1, le=65535)
    enabled: bool = True


class P2PNetworkConfigCreate(P2PNetworkConfigBase):
    psk: str | None = Field(None, min_length=8, max_length=512)


class P2PNetworkConfigUpdate(BaseModel):
    network_name: str | None = Field(None, min_length=1, max_length=255)
    listen_host: str | None = Field(None, min_length=1, max_length=255)
    listen_port: int | None = Field(None, ge=1, le=65535)
    enabled: bool | None = None
    psk: str | None = Field(None, min_length=8, max_length=512)


class P2PNetworkConfigResponse(P2PNetworkConfigBase):
    id: int
    created_at: datetime
    updated_at: datetime | None = None

    class Config:
        from_attributes = True


class P2PNetworkConfigSetupResponse(P2PNetworkConfigResponse):
    setup_psk: str | None = None


class P2PPeerJoinRequest(BaseModel):
    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(..., ge=1, le=65535)
    psk: str = Field(..., min_length=8, max_length=512)
    peer_name: str | None = Field(None, min_length=1, max_length=255)


class P2PManifestPushRequest(BaseModel):
    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(..., ge=1, le=65535)
    peer_name: str | None = Field(None, min_length=1, max_length=255)
    files: list[dict[str, Any]] = Field(default_factory=list)


class P2PPeerResponse(BaseModel):
    id: int
    peer_name: str
    peer_id: str
    host: str
    port: int
    status: P2PPeerStatus
    last_seen_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None
    file_count: int = 0

    class Config:
        from_attributes = True


class P2PRemoteFileCacheResponse(BaseModel):
    id: int
    peer_id: int
    remote_file_id: str
    path_id: int | None = None
    file_path: str
    display_file_path: str
    relative_path: str | None = None
    storage_type: StorageType
    file_size: int
    file_mtime: datetime | None = None
    checksum: str | None = None
    mime_type: str | None = None
    file_extension: str | None = None
    path_name: str | None = None
    last_announced_at: datetime

    class Config:
        from_attributes = True


class P2PNetworkStatsResponse(BaseModel):
    network_configured: bool
    backend: str
    node_running: bool
    total_peers: int
    connected_peers: int
    degraded_peers: int
    remote_cached_files: int
    cluster_file_count: int
    health: str


class P2PNetworkPskResponse(BaseModel):
    psk: str
    note: str


class P2PCurrentPskResponse(BaseModel):
    psk: str | None = None
    available: bool


class P2PPskAcceptRequest(BaseModel):
    encrypted_new_psk: str = Field(..., min_length=1)


class P2PPskRotationResponse(BaseModel):
    psk: str
    updated_peers: list[str]
    offline_peers: list[str]


class P2PPullRequest(BaseModel):
    remote_file_cache_ids: list[int] = Field(..., min_length=1)
    local_path_id: int = Field(..., ge=1)


class P2PPullResultItem(BaseModel):
    id: int
    dest_path: str
    filename: str


class P2PPullErrorItem(BaseModel):
    id: int
    error: str


class P2PPullResponse(BaseModel):
    pulled: int
    failed: int
    results: list[P2PPullResultItem]
    errors: list[P2PPullErrorItem]


class RelocationTaskBase(BaseModel):
    """Base schema for relocation tasks."""

    task_id: str
    inventory_id: int
    file_path: str
    source_location_id: int
    source_location_name: str
    target_location_id: int
    target_location_name: str
    status: str
    bytes_total: int
    bytes_transferred: int
    error_message: str | None = None
    new_file_path: str | None = None
    destination_path: str | None = None
    percent_complete: float = 0.0

    model_config = ConfigDict(from_attributes=True)


class RelocationTaskOut(RelocationTaskBase):
    """Schema for outgoing relocation task data."""

    id: int | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None


class FreezingFileSchema(BaseModel):
    """Schema for files currently being frozen or thawed."""

    inventory_id: int
    file_path: str
    destination_path: str | None = None
    operation_type: str
    source_label: str
    target_label: str
    file_size: int
    transferred_bytes: int = 0
    total_bytes: int = 0
    transfer_rate_bytes_per_sec: int = 0
    eta_seconds: int | None = None
    percent_complete: int = 0
    error_message: str | None = None


class ConflictCheckRequest(BaseModel):
    """Request to check for file conflicts before transfer."""

    relative_path: str
    remote_path_id: int
    storage_type: StorageType
    source_checksum: str | None = None  # For COMPARE mode


class ConflictCheckResponse(BaseModel):
    """Response indicating if a file conflict exists."""

    exists: bool
    file_size: int | None = None
    checksum: str | None = None
    modified_time: datetime | None = None
    conflict: bool  # True if exists and checksums differ (or no checksum to compare)


class RemoteFileListItem(BaseModel):
    """A file available for pull transfer from a remote instance."""

    inventory_id: int
    file_path: str
    relative_path: str
    file_size: int
    storage_type: str
    file_mtime: float | None = None
    checksum: str | None = None


class RemoteFileListResponse(BaseModel):
    """Response for browsing files on a remote instance."""

    path_name: str
    files: list[RemoteFileListItem]
    total_count: int


class ServerEncryptionKeyResponse(BaseModel):
    """Schema for server encryption key response."""

    id: int
    fingerprint: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ========================================
# Identity Export/Import Schemas
# ========================================


class IdentityExportResponse(BaseModel):
    """Response containing all identity keys in PEM format (Private & Public)."""

    signing_private_key: str
    signing_public_key: str
    kx_private_key: str
    kx_public_key: str


class IdentityPublicExportResponse(BaseModel):
    """Response containing public identity keys in PEM format."""

    signing_public_key: str
    kx_public_key: str


class PrivateExportRequest(BaseModel):
    """Request to export private keys (requires password)."""

    password: str


class IdentityImportRequest(BaseModel):
    """Request to import identity private keys."""

    signing_private_key: str
    kx_private_key: str
    password: str
    confirm_replace: bool = False


# ========================================
# File Browser Schemas
# ========================================


class BrowserItem(BaseModel):
    """Schema for a file or directory in the browser."""

    name: str = Field(..., description="File or directory name")
    path: str = Field(..., description="Absolute path to the file or directory")
    is_dir: bool = Field(..., description="Whether this is a directory")
    size: int = Field(0, description="File size in bytes (0 for directories)")
    modified: float = Field(..., description="Last modified timestamp")
    inventory_status: str | None = Field(
        None, description="Inventory status: 'HOT', 'COLD', or None if not tracked"
    )


class BrowserResponse(BaseModel):
    """Response for directory browsing."""

    current_path: str = Field(..., description="Current directory path")
    total_items: int = Field(..., description="Total number of items in current directory")
    total_files: int = Field(0, description="Number of files in current directory")
    total_dirs: int = Field(0, description="Number of directories in current directory")
    items: list[BrowserItem] = Field(default_factory=list, description="List of items in directory")


# ========================================
# SMTP Global Settings Schema
# ========================================


class SMTPSettingsUpdate(BaseModel):
    """Schema to update global SMTP settings."""

    smtp_host: str | None = Field(None, description="SMTP server hostname")
    smtp_port: int | None = Field(587, description="SMTP server port")
    smtp_user: str | None = Field(None, description="SMTP username")
    smtp_password: str | None = Field(None, description="SMTP password")
    smtp_sender: str | None = Field(None, description="SMTP sender address")
    smtp_use_tls: bool | None = Field(True, description="Use TLS encryption")


class PlaybackWebhookSettingsUpdate(BaseModel):
    """Update playback webhook path mapping and pre-thaw behavior."""

    incoming_path_prefix: str | None = None
    local_path_prefix: str | None = None
    pre_thaw_next_episodes: StrictInt = Field(1, ge=0, le=5)


class PlexSettingsUpdate(BaseModel):
    """Update optional Plex Media Server integration settings."""

    plex_enabled: bool | None = None
    plex_url: str | None = None
    plex_token: str | None = None
    plex_sync_interval_minutes: StrictInt | None = Field(None, ge=5, le=1440)
    incoming_path_prefix: str | None = None
    local_path_prefix: str | None = None
    plex_keep_hot_collections: str | None = None
    plex_keep_hot_labels: str | None = None
    plex_protect_on_deck: bool | None = None
    plex_protect_active_sessions: bool | None = None


class PlexTestConnectionResponse(BaseModel):
    ok: bool
    message: str | None = None
    machine_identifier: str | None = None
    version: str | None = None
    platform: str | None = None


class PlexSyncNowResponse(BaseModel):
    matched_files_updated: int
    protected_keep_hot: int
    protected_on_deck: int
    sections_scanned: int
    errors: list[str] = Field(default_factory=list)


# Rebuild models to resolve forward references
MonitoredPath.model_rebuild()
FileInventory.model_rebuild()
PaginatedFileInventory.model_rebuild()
