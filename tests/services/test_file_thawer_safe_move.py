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
from app.utils.safe_thaw_move import is_regular_file_nofollow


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


def _inventory(db_session, monitored, path: Path, storage_type: StorageType) -> FileInventory:
    now = datetime.now(UTC)
    inv = FileInventory(
        path_id=monitored.id,
        file_path=str(path),
        storage_type=storage_type,
        status=FileStatus.ACTIVE,
        file_size=path.stat().st_size if path.exists() else 0,
        file_mtime=now,
        last_seen=now,
    )
    db_session.add(inv)
    return inv


@pytest.mark.unit
def test_file_record_thaw_rejects_symlinked_hot_parent(db_session, move_setup):
    hot_dir, cold_dir, outside, monitored, cold_loc = move_setup
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"cold-data")

    hot_parent = hot_dir / "Show"
    hot_parent.symlink_to(outside)
    hot_target = hot_parent / "movie.mkv"

    _inventory(db_session, monitored, cold_file, StorageType.COLD)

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


@pytest.mark.unit
def test_file_record_copy_thaw_succeeds_with_existing_hot_file(db_session, move_setup):
    hot_dir, cold_dir, _, monitored, cold_loc = move_setup
    hot_file = hot_dir / "movie.mkv"
    hot_file.write_bytes(b"hot-copy")
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"cold-copy")

    _inventory(db_session, monitored, cold_file, StorageType.COLD)

    record = FileRecord(
        path_id=monitored.id,
        original_path=str(hot_file),
        cold_storage_path=str(cold_file),
        file_size=len(b"cold-copy"),
        operation_type=OperationType.COPY,
        criteria_matched="[]",
        cold_storage_location_id=cold_loc.id,
    )
    db_session.add(record)
    db_session.commit()

    success, error = FileThawer.thaw_file(record, db=db_session, skip_open_file_check=True)
    assert success is True, error
    assert hot_file.read_bytes() == b"hot-copy"
    assert not cold_file.exists()
    assert db_session.query(FileRecord).count() == 0


@pytest.mark.unit
def test_symlink_mode_rejects_symlinked_hot_parent(db_session, move_setup):
    hot_dir, cold_dir, outside, monitored, cold_loc = move_setup
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"cold")

    hot_parent = hot_dir / "Show"
    hot_parent.symlink_to(outside)
    hot_link = hot_parent / "movie.mkv"
    hot_link.symlink_to(cold_file)

    monitored.operation_type = OperationType.SYMLINK
    db_session.commit()

    _inventory(db_session, monitored, cold_file, StorageType.COLD)
    record = FileRecord(
        path_id=monitored.id,
        original_path=str(hot_link),
        cold_storage_path=str(cold_file),
        file_size=len(b"cold"),
        operation_type=OperationType.SYMLINK,
        criteria_matched="[]",
        cold_storage_location_id=cold_loc.id,
    )
    db_session.add(record)
    db_session.commit()

    success, error = FileThawer.thaw_file(record, db=db_session, skip_open_file_check=True)
    assert success is False, error
    assert error is not None
    assert cold_file.exists()
    escaped = outside / "movie.mkv"
    assert not is_regular_file_nofollow(escaped)


@pytest.mark.unit
def test_null_cold_location_id_rejects_symlinked_hot_parent(db_session, move_setup):
    hot_dir, cold_dir, outside, monitored, _cold_loc = move_setup
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"x")
    hot_parent = hot_dir / "Show"
    hot_parent.symlink_to(outside)
    hot_target = hot_parent / "movie.mkv"

    _inventory(db_session, monitored, cold_file, StorageType.COLD)
    record = FileRecord(
        path_id=monitored.id,
        original_path=str(hot_target),
        cold_storage_path=str(cold_file),
        file_size=1,
        operation_type=OperationType.MOVE,
        criteria_matched="[]",
        cold_storage_location_id=None,
    )
    db_session.add(record)
    db_session.commit()

    success, error = FileThawer.thaw_file(record, db=db_session, skip_open_file_check=True)
    assert success is False
    assert cold_file.exists()


@pytest.mark.unit
def test_null_cold_location_id_resolves_via_monitored_storage(db_session, move_setup):
    hot_dir, cold_dir, _, monitored, cold_loc = move_setup
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"resolved")
    hot_target = hot_dir / "movie.mkv"

    _inventory(db_session, monitored, cold_file, StorageType.COLD)
    record = FileRecord(
        path_id=monitored.id,
        original_path=str(hot_target),
        cold_storage_path=str(cold_file),
        file_size=len(b"resolved"),
        operation_type=OperationType.MOVE,
        criteria_matched="[]",
        cold_storage_location_id=None,
    )
    db_session.add(record)
    db_session.commit()

    success, error = FileThawer.thaw_file(record, db=db_session, skip_open_file_check=True)
    assert success is True, error
    assert hot_target.read_bytes() == b"resolved"
    assert not cold_file.exists()
