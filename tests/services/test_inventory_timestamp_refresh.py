"""Inventory metadata refresh during scans."""

from datetime import UTC, datetime, timedelta

from app.models import FileInventory, FileStatus, StorageType
from app.services.file_workflow_service import FileWorkflowService


def test_inventory_refreshes_timestamps_without_size_change(
    db_session, monitored_path_factory, tmp_path
):
    hot_dir = tmp_path / "hot"
    hot_dir.mkdir()
    monitored_path = monitored_path_factory("refresh-path", str(hot_dir))
    service = FileWorkflowService()
    old_mtime = datetime.now(tz=UTC) - timedelta(days=30)
    new_mtime = datetime.now(tz=UTC) - timedelta(days=1)
    new_atime = datetime.now(tz=UTC) - timedelta(hours=2)

    entry = FileInventory(
        path_id=monitored_path.id,
        file_path=str(hot_dir / "example.bin"),
        storage_type=StorageType.HOT,
        file_size=100,
        file_mtime=old_mtime,
        file_atime=old_mtime,
        file_ctime=old_mtime,
        status=FileStatus.ACTIVE,
    )
    db_session.add(entry)
    db_session.commit()

    files = [
        {
            "path": str(hot_dir / "example.bin"),
            "size": 100,
            "mtime": new_mtime,
            "atime": new_atime,
            "ctime": new_atime,
        }
    ]
    service._update_db_entries_batch(monitored_path, files, StorageType.HOT, db_session)
    db_session.refresh(entry)

    def _as_utc(dt):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt

    assert _as_utc(entry.file_mtime) == new_mtime
    assert _as_utc(entry.file_atime) == new_atime
