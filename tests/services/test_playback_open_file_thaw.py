"""Playback webhook bypasses open-file skip (Plex holds cold file while playing)."""

from pathlib import Path
from unittest.mock import patch

import pytest

from app.models import ColdStorageLocation, MonitoredPath, ScanStatus
from app.services.file_workflow_service import FileWorkflowService


@pytest.fixture
def monitored_path(db_session, tmp_path):
    hot_dir = tmp_path / "hot"
    hot_dir.mkdir()
    cold_dir = tmp_path / "cold"
    cold_dir.mkdir()
    cold_loc = ColdStorageLocation(name="Cold", path=str(cold_dir))
    db_session.add(cold_loc)
    db_session.flush()
    path = MonitoredPath(
        name="Path",
        source_path=str(hot_dir),
        operation_type="move",
        last_scan_status=ScanStatus.SUCCESS,
        enabled=True,
    )
    path.storage_locations.append(cold_loc)
    db_session.add(path)
    db_session.commit()
    db_session.refresh(path)
    return path


@pytest.mark.unit
def test_thaw_single_file_skips_open_file_by_default(monitored_path, db_session, tmp_path):
    hot_root = Path(monitored_path.source_path)
    cold_root = Path(monitored_path.storage_locations[0].path)
    cold_file = cold_root / "movie.mkv"
    cold_file.write_bytes(b"cold")
    hot_target = hot_root / "movie.mkv"

    service = FileWorkflowService()
    original_close = db_session.close
    db_session.close = lambda: None
    try:
        with (
            patch(
                "app.services.file_workflow_service.SessionFactory",
                side_effect=lambda: db_session,
            ),
            patch(
                "app.services.file_workflow_service.is_file_open_by_other_process",
                return_value=True,
            ),
            patch("app.services.file_workflow_service.scan_progress_manager") as mock_progress,
        ):
            mock_progress.start_file_operation.return_value = "op"
            result = service._thaw_single_file(hot_target, cold_file, monitored_path)
    finally:
        db_session.close = original_close

    assert result.get("skipped") is True
    assert cold_file.exists()


@pytest.mark.unit
def test_thaw_single_file_playback_skips_open_check(monitored_path, db_session, tmp_path):
    hot_root = Path(monitored_path.source_path)
    cold_root = Path(monitored_path.storage_locations[0].path)
    cold_file = cold_root / "movie.mkv"
    cold_file.write_bytes(b"cold-data")
    hot_target = hot_root / "movie.mkv"

    service = FileWorkflowService()
    original_close = db_session.close
    db_session.close = lambda: None
    try:
        with (
            patch(
                "app.services.file_workflow_service.SessionFactory",
                side_effect=lambda: db_session,
            ),
            patch(
                "app.services.file_workflow_service.is_file_open_by_other_process",
                return_value=True,
            ),
            patch("app.services.file_workflow_service.scan_progress_manager") as mock_progress,
        ):
            mock_progress.start_file_operation.return_value = "op"
            result = service._thaw_single_file(
                hot_target,
                cold_file,
                monitored_path,
                skip_open_file_check=True,
            )
    finally:
        db_session.close = original_close

    assert result["success"] is True
    assert hot_target.read_bytes() == b"cold-data"
    assert not cold_file.exists()
