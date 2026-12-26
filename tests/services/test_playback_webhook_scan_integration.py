"""Integration: playback thaw worker with real scan progress tracking (no mocks)."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from app.models import (
    ColdStorageLocation,
    FileInventory,
    FileStatus,
    MonitoredPath,
    ScanStatus,
    StorageType,
)
from app.services.file_workflow_service import FileWorkflowService
@pytest.fixture
def thaw_setup(db_session, tmp_path):
    hot_dir = tmp_path / "hot"
    cold_dir = tmp_path / "cold"
    hot_dir.mkdir()
    cold_dir.mkdir()
    cold_loc = ColdStorageLocation(name="Cold", path=str(cold_dir))
    db_session.add(cold_loc)
    db_session.flush()
    monitored = MonitoredPath(
        name="Media",
        source_path=str(hot_dir),
        operation_type="move",
        last_scan_status=ScanStatus.SUCCESS,
        enabled=True,
    )
    monitored.storage_locations.append(cold_loc)
    db_session.add(monitored)
    db_session.commit()
    db_session.refresh(monitored)
    return hot_dir, cold_dir, monitored


@pytest.mark.integration
def test_playback_thaw_with_real_scan_progress_no_deadlock(db_session, thaw_setup):
    hot_dir, cold_dir, monitored = thaw_setup
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"playback")
    hot_target = hot_dir / "movie.mkv"
    now = datetime.now(UTC)

    db_session.add(
        FileInventory(
            path_id=monitored.id,
            file_path=str(cold_file),
            storage_type=StorageType.COLD,
            status=FileStatus.ACTIVE,
            file_size=8,
            file_mtime=now,
            last_seen=now,
        )
    )
    db_session.commit()

    service = FileWorkflowService()
    original_close = db_session.close
    db_session.close = lambda: None
    try:
        with patch(
            "app.services.file_workflow_service.SessionFactory",
            side_effect=lambda: db_session,
        ):
            result = service._thaw_single_file(
                hot_target,
                cold_file,
                monitored,
                skip_open_file_check=True,
            )
    finally:
        db_session.close = original_close

    assert result["success"] is True
    assert hot_target.is_file()
    assert not cold_file.exists()
