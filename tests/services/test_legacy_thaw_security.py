"""Workflow-level tests for legacy (no FileRecord) thaw TOCTOU hardening."""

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
def monitored_path(db_session, tmp_path):
    hot_dir = tmp_path / "hot"
    hot_dir.mkdir(exist_ok=True)
    cold_dir = tmp_path / "cold"
    cold_dir.mkdir(exist_ok=True)

    cold_loc = ColdStorageLocation(name="TestColdLoc", path=str(cold_dir))
    db_session.add(cold_loc)
    db_session.flush()

    path = MonitoredPath(
        name="Test Path",
        source_path=str(hot_dir),
        operation_type="move",
        last_scan_status=ScanStatus.SUCCESS,
    )
    path.storage_locations.append(cold_loc)
    db_session.add(path)
    db_session.commit()
    db_session.refresh(path)
    return path


@pytest.fixture
def file_inventory(db_session, monitored_path):
    def _create_inventory(file_path, storage_type, status):
        inventory = FileInventory(
            path_id=monitored_path.id,
            file_path=str(file_path),
            storage_type=storage_type,
            status=status,
            file_size=1024,
            file_mtime=datetime.now(UTC),
            last_seen=datetime.now(UTC),
        )
        db_session.add(inventory)
        db_session.commit()
        db_session.refresh(inventory)
        return inventory

    return _create_inventory


def _run_legacy_thaw(service, db_session, hot_target, cold_path, monitored_path):
    original_close = db_session.close
    db_session.close = lambda: None
    try:
        with (
            patch(
                "app.services.file_workflow_service.SessionFactory",
                side_effect=lambda: db_session,
            ),
            patch("app.services.file_workflow_service.scan_progress_manager") as mock_progress,
        ):
            mock_progress.start_file_operation.return_value = "op"
            return service._thaw_single_file(hot_target, cold_path, monitored_path)
    finally:
        db_session.close = original_close


@pytest.mark.unit
def test_thaw_single_file_rejects_cold_symlink_swap(
    monitored_path, file_inventory, db_session, tmp_path
):
    hot_root = Path(monitored_path.source_path)
    cold_root = Path(monitored_path.storage_locations[0].path)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.mkv"
    victim.write_bytes(b"victim-data")

    cold_path = cold_root / "movie.mkv"
    cold_path.write_bytes(b"cold")
    hot_target = hot_root / "movie.mkv"
    cold_path.unlink()
    cold_path.symlink_to(victim)

    file_inventory(str(cold_root / "movie.mkv"), StorageType.COLD, FileStatus.ACTIVE)

    service = FileWorkflowService()
    result = _run_legacy_thaw(service, db_session, hot_target, cold_path, monitored_path)

    assert result["success"] is True
    assert result.get("skipped") is True
    assert victim.read_bytes() == b"victim-data"
    assert cold_path.is_symlink()
    assert not hot_target.exists()


@pytest.mark.unit
def test_thaw_single_file_rejects_hot_parent_symlink_escape(
    monitored_path, file_inventory, db_session, tmp_path
):
    hot_root = Path(monitored_path.source_path)
    cold_root = Path(monitored_path.storage_locations[0].path)
    outside = tmp_path / "outside_escape"
    outside.mkdir()

    movies = hot_root / "movies"
    movies.mkdir()
    movies.rmdir()
    movies.symlink_to(outside)

    cold_file = cold_root / "movies" / "title.mkv"
    cold_file.parent.mkdir(parents=True)
    cold_file.write_bytes(b"data")
    hot_target = hot_root / "movies" / "title.mkv"

    file_inventory(str(cold_file), StorageType.COLD, FileStatus.ACTIVE)

    service = FileWorkflowService()
    result = _run_legacy_thaw(service, db_session, hot_target, cold_file, monitored_path)

    assert result["success"] is True
    assert result.get("skipped") is True
    assert cold_file.exists()
    assert list(outside.iterdir()) == []
    assert not hot_target.exists()


@pytest.mark.unit
def test_thaw_single_file_rejects_existing_hot_regular_file(
    monitored_path, file_inventory, db_session
):
    hot_root = Path(monitored_path.source_path)
    cold_root = Path(monitored_path.storage_locations[0].path)

    cold_file = cold_root / "show.mkv"
    cold_file.write_bytes(b"cold-content")
    hot_target = hot_root / "show.mkv"
    hot_target.write_text("keep-hot")

    file_inventory(str(cold_file), StorageType.COLD, FileStatus.ACTIVE)

    service = FileWorkflowService()
    result = _run_legacy_thaw(service, db_session, hot_target, cold_file, monitored_path)

    assert result["success"] is True
    assert result.get("skipped") is True
    assert hot_target.read_text() == "keep-hot"
    assert cold_file.read_bytes() == b"cold-content"


@pytest.mark.unit
def test_thaw_single_file_rejects_checksum_mismatch(
    monitored_path, file_inventory, db_session, mocker
):
    hot_root = Path(monitored_path.source_path)
    cold_root = Path(monitored_path.storage_locations[0].path)

    cold_file = cold_root / "verify.mkv"
    cold_file.write_bytes(b"payload")
    hot_target = hot_root / "verify.mkv"

    file_inventory(str(cold_file), StorageType.COLD, FileStatus.ACTIVE)

    def fake_checksum(path):
        return "aaa-before" if Path(path).parent == cold_root else "bbb-after"

    mocker.patch(
        "app.services.file_workflow_service.checksum_verifier.calculate_checksum",
        side_effect=fake_checksum,
    )

    service = FileWorkflowService()
    result = _run_legacy_thaw(service, db_session, hot_target, cold_file, monitored_path)

    assert result["success"] is False
    assert "Checksum" in (result.get("error") or "")
    assert not hot_target.exists()
    assert cold_file.exists()
    assert cold_file.read_bytes() == b"payload"
