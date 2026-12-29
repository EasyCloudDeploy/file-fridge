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


def _plex_sync_fixture(db_session: Session, *, keep_hot: bool = False, on_deck: bool = False):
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
        plex_keep_hot=keep_hot,
        plex_on_deck=on_deck,
    )
    db_session.add(row)
    metadata = InstanceMetadata(instance_uuid="uuid-consecutive")
    metadata.plex_enabled = True
    metadata.plex_url = "http://127.0.0.1:32400"
    metadata.plex_token = "tok"
    metadata.plex_keep_hot_collections = "favorites"
    metadata.plex_protect_on_deck = True
    db_session.add(metadata)
    db_session.commit()
    return row


def _collection_movie_item():
    return {
        "Collection": [{"tag": "Favorites"}],
        "Media": [{"Part": [{"file": "/hot/media/movie.mkv"}]}],
    }


def test_plex_sync_consecutive_runs_preserve_keep_hot_and_on_deck(db_session: Session):
    row = _plex_sync_fixture(db_session, keep_hot=True, on_deck=True)

    mock_client = MagicMock()
    mock_client.library_sections.return_value = [{"key": "1", "type": "movie"}]
    mock_client.section_all.return_value = [_collection_movie_item()]
    mock_client.on_deck.return_value = [_collection_movie_item()]

    service = PlexSyncService()
    with patch.object(service, "build_client", return_value=mock_client):
        service.sync_metadata(db_session)
        db_session.refresh(row)
        assert row.plex_keep_hot is True
        assert row.plex_on_deck is True
        service.sync_metadata(db_session)
        db_session.refresh(row)
        assert row.plex_keep_hot is True
        assert row.plex_on_deck is True


def test_plex_sync_partial_fetch_preserves_keep_hot(db_session: Session):
    row = _plex_sync_fixture(db_session, keep_hot=True)
    untouched = FileInventory(
        path_id=row.path_id,
        file_path="/hot/media/other.mkv",
        storage_type=StorageType.HOT,
        file_size=500,
        file_mtime=datetime.now(tz=UTC),
        plex_keep_hot=True,
    )
    db_session.add(untouched)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.library_sections.return_value = [
        {"key": "1", "type": "movie"},
        {"key": "2", "type": "show"},
    ]

    def section_all(section_id):
        if str(section_id) == "2":
            raise PlexClientError("show tree unavailable")
        return []

    mock_client.section_all.side_effect = section_all
    mock_client.on_deck.return_value = []

    service = PlexSyncService()
    with patch.object(service, "build_client", return_value=mock_client):
        result = service.sync_metadata(db_session)

    db_session.refresh(untouched)
    assert result.errors
    assert untouched.plex_keep_hot is True


def test_plex_sync_skipped_when_already_running(db_session: Session):
    service = PlexSyncService()
    assert service._sync_lock.acquire(blocking=False)
    try:
        result = service.sync_metadata(db_session)
        assert result.skipped is True
    finally:
        service._sync_lock.release()
