"""FileRecord local thaws must use safe_thaw_move containment checks."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.models import (
    ColdStorageLocation,
    FileInventory,
    FileRecord,
    FileStatus,
    MonitoredPath,
    OperationType,
    ScanStatus,
    StorageType,
)
from app.services.file_thawer import FileThawer


@pytest.fixture
def move_setup(db_session, tmp_path):
    hot_dir = tmp_path / "hot"
    cold_dir = tmp_path / "cold"
    outside = tmp_path / "outside"
    hot_dir.mkdir()
    cold_dir.mkdir()
    outside.mkdir()

    cold_loc = ColdStorageLocation(name="Cold", path=str(cold_dir))
    db_session.add(cold_loc)
    db_session.flush()

    monitored = MonitoredPath(
        name="TV",
        source_path=str(hot_dir),
        operation_type="move",
        last_scan_status=ScanStatus.SUCCESS,
        enabled=True,
    )
    monitored.storage_locations.append(cold_loc)
    db_session.add(monitored)
    db_session.commit()
    db_session.refresh(monitored)
    return hot_dir, cold_dir, outside, monitored, cold_loc


@pytest.mark.unit
def test_file_record_thaw_rejects_symlinked_hot_parent(db_session, move_setup):
    hot_dir, cold_dir, outside, monitored, cold_loc = move_setup
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"cold-data")

    hot_parent = hot_dir / "Show"
    hot_parent.symlink_to(outside)
    hot_target = hot_parent / "movie.mkv"

    now = datetime.now(UTC)
    inventory = FileInventory(
        path_id=monitored.id,
        file_path=str(cold_file),
        storage_type=StorageType.COLD,
        status=FileStatus.ACTIVE,
        file_size=len(b"cold-data"),
        file_mtime=now,
        last_seen=now,
    )
    db_session.add(inventory)

    record = FileRecord(
        path_id=monitored.id,
        original_path=str(hot_target),
        cold_storage_path=str(cold_file),
        file_size=len(b"cold-data"),
        operation_type=OperationType.MOVE,
        criteria_matched="[]",
        cold_storage_location_id=cold_loc.id,
    )
    db_session.add(record)
    db_session.commit()

    success, error = FileThawer.thaw_file(
        record,
        db=db_session,
        skip_open_file_check=True,
    )
    assert success is False
    assert error is not None
    assert "Unsafe" in error
    assert cold_file.exists()
    assert not (outside / "movie.mkv").exists()
