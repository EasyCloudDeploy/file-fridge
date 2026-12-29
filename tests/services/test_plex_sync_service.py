"""Plex sync service behavior with mocked HTTP."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from sqlalchemy.orm import Session

from app.models import FileInventory, InstanceMetadata, MonitoredPath, StorageType
from app.services.plex_client import PlexClientError
from app.services.plex_sync_service import PlexSyncService, _merge_last_played


def test_merge_last_played_non_clobbering():
    newer = datetime.now(tz=UTC)
    older = newer - timedelta(days=30)
    assert _merge_last_played(newer, older) == newer
    assert _merge_last_played(None, older) == older


def test_plex_sync_updates_inventory(db_session: Session):
    path = MonitoredPath(
        name="media",
        source_path="/hot/media",
        check_interval_seconds=3600,
        operation_type="symlink",
        enabled=True,
    )
    db_session.add(path)
    db_session.flush()

    row = FileInventory(
        path_id=path.id,
        file_path="/hot/media/movie.mkv",
        storage_type=StorageType.HOT,
        file_size=1000,
        file_mtime=datetime.now(tz=UTC),
    )
    db_session.add(row)

    metadata = InstanceMetadata(instance_uuid="uuid-plex-test")
    metadata.plex_enabled = True
    metadata.plex_url = "http://127.0.0.1:32400"
    metadata.plex_token = "tok"
    db_session.add(metadata)
    db_session.commit()

    existing_play = datetime.now(tz=UTC)
    row.last_played_at = existing_play
    db_session.commit()

    plex_ts = int((existing_play - timedelta(days=1)).timestamp())

    mock_client = MagicMock()
    mock_client.library_sections.return_value = [{"key": "1", "type": "movie"}]
    mock_client.section_all.return_value = [
        {
            "lastViewedAt": plex_ts,
            "addedAt": plex_ts,
            "viewCount": 3,
            "Media": [{"Part": [{"file": "/hot/media/movie.mkv"}]}],
        }
    ]
    mock_client.on_deck.return_value = []

    service = PlexSyncService()
    with patch.object(service, "build_client", return_value=mock_client):
        result = service.sync_metadata(db_session)

    db_session.refresh(row)
    assert result.matched_files_updated == 1
    assert row.last_played_at.replace(tzinfo=UTC) == existing_play
    assert row.plex_view_count == 3


def test_fetch_active_stream_paths_disabled(db_session: Session):
    service = PlexSyncService()
    assert service.fetch_active_stream_paths(db_session) == set()


def test_fetch_active_stream_paths_translate(db_session: Session):
    metadata = InstanceMetadata(instance_uuid="uuid-sessions")
    metadata.plex_enabled = True
    metadata.plex_url = "http://127.0.0.1:32400"
    metadata.plex_token = "tok"
    metadata.plex_protect_active_sessions = True
    db_session.add(metadata)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.status_sessions.return_value = [
        {"Media": [{"Part": [{"file": "/data/movie.mkv"}]}]},
    ]

    service = PlexSyncService()
    with patch.object(service, "build_client", return_value=mock_client):
        paths = service.fetch_active_stream_paths(db_session)
    assert "/data/movie.mkv" in paths


def test_plex_client_not_called_when_disabled(db_session: Session):
    with patch("app.services.plex_sync_service.PlexClient") as mock_cls:
        service = PlexSyncService()
        service.sync_metadata(db_session)
        mock_cls.assert_not_called()


def test_plex_sync_library_failure_preserves_protection_flags(db_session: Session):
    path = MonitoredPath(
        name="media",
        source_path="/hot/media",
        check_interval_seconds=3600,
        operation_type="symlink",
        enabled=True,
    )
    db_session.add(path)
    db_session.flush()
    row = FileInventory(
        path_id=path.id,
        file_path="/hot/media/show.mkv",
        storage_type=StorageType.HOT,
        file_size=500,
        file_mtime=datetime.now(tz=UTC),
        plex_on_deck=True,
        plex_keep_hot=True,
    )
    db_session.add(row)
    metadata = InstanceMetadata(instance_uuid="uuid-plex-fail")
    metadata.plex_enabled = True
    metadata.plex_url = "http://127.0.0.1:32400"
    metadata.plex_token = "tok"
    db_session.add(metadata)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.library_sections.side_effect = PlexClientError("down")

    service = PlexSyncService()
    with patch.object(service, "build_client", return_value=mock_client):
        result = service.sync_metadata(db_session)

    db_session.refresh(row)
    assert result.errors
    assert row.plex_on_deck is True
    assert row.plex_keep_hot is True
