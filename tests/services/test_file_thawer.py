
import pytest

from pathlib import Path

from app.models import (
    ColdStorageBackendType,
    FileRecord,
    FileStatus,
    MonitoredPath,
    OperationType,
    PinnedFile,
    StorageType,
)
from app.services.file_thawer import FileThawer


def _wire_local_thaw_roots(
    db_session, inv, storage_location, *, hot_root: Path, cold_root: Path
) -> None:
    monitored = db_session.query(MonitoredPath).filter(MonitoredPath.id == inv.path_id).one()
    monitored.source_path = str(hot_root)
    storage_location.path = str(cold_root)
    db_session.commit()


@pytest.mark.unit
class TestFileThawer:
    def test_thaw_file_move_success(
        self, db_session, tmp_path, file_inventory_factory, storage_location
    ):
        """Test thawing a MOVE operation."""
        hot_dir = tmp_path / "hot"
        hot_dir.mkdir(parents=True, exist_ok=True)
        hot_file = hot_dir / "test.txt"

        cold_dir = tmp_path / "cold"
        cold_dir.mkdir(parents=True, exist_ok=True)
        cold_file = cold_dir / "test.txt"
        cold_file.write_text("content")

        inv = file_inventory_factory(path=str(cold_file), storage_type=StorageType.COLD)
        _wire_local_thaw_roots(
            db_session, inv, storage_location, hot_root=hot_dir, cold_root=cold_dir
        )

        record = FileRecord(
            path_id=inv.path_id,
            original_path=str(hot_file),
            cold_storage_path=str(cold_file),
            file_size=7,
            operation_type=OperationType.MOVE,
            cold_storage_location_id=storage_location.id,
        )
        db_session.add(record)
        db_session.commit()

        success, error = FileThawer.thaw_file(record, db=db_session)

        assert success is True, f"Thaw failed: {error}"
        assert not cold_file.exists()
        assert hot_file.exists()
        assert hot_file.read_text() == "content"

        db_session.refresh(inv)
        assert inv.storage_type == StorageType.HOT
        assert inv.file_path == str(hot_file)
        assert inv.status == FileStatus.ACTIVE
        assert db_session.query(FileRecord).count() == 0

    def test_thaw_file_encrypted_success(
        self, db_session, tmp_path, file_inventory_factory, storage_location
    ):
        """Test thawing an encrypted file."""
        hot_dir = tmp_path / "hot"
        hot_dir.mkdir(parents=True, exist_ok=True)
        hot_file = hot_dir / "test.txt"

        cold_dir = tmp_path / "cold"
        cold_dir.mkdir(parents=True, exist_ok=True)
        cold_file = cold_dir / "test.txt.ffenc"

        # Actually encrypt it
        from app.services.encryption_service import file_encryption_service
        temp_src = tmp_path / "temp_src"
        temp_src.write_text("encrypted content")
        file_encryption_service.encrypt_file(db_session, temp_src, cold_file)

        inv = file_inventory_factory(path=str(cold_file), storage_type=StorageType.COLD, is_encrypted=True)
        _wire_local_thaw_roots(
            db_session, inv, storage_location, hot_root=hot_dir, cold_root=cold_dir
        )

        record = FileRecord(
            path_id=inv.path_id,
            original_path=str(hot_file),
            cold_storage_path=str(cold_file),
            file_size=17,
            operation_type=OperationType.MOVE,
            cold_storage_location_id=storage_location.id,
        )
        db_session.add(record)
        db_session.commit()

        success, error = FileThawer.thaw_file(record, db=db_session)

        assert success is True, f"Thaw failed: {error}"
        assert not cold_file.exists()
        assert hot_file.exists()
        assert hot_file.read_text() == "encrypted content"

        db_session.refresh(inv)
        assert inv.is_encrypted is False
        assert inv.storage_type == StorageType.HOT

    def test_thaw_file_copy_success(
        self, db_session, tmp_path, file_inventory_factory, storage_location
    ):
        """Test thawing a COPY operation."""
        hot_dir = tmp_path / "hot"
        hot_dir.mkdir(parents=True, exist_ok=True)
        hot_file = hot_dir / "test.txt"
        hot_file.write_text("content") # Still exists for COPY

        cold_dir = tmp_path / "cold"
        cold_dir.mkdir(parents=True, exist_ok=True)
        cold_file = cold_dir / "test.txt"
        cold_file.write_text("content")

        inv = file_inventory_factory(path=str(cold_file), storage_type=StorageType.COLD)
        _wire_local_thaw_roots(
            db_session, inv, storage_location, hot_root=hot_dir, cold_root=cold_dir
        )
        record = FileRecord(
            path_id=inv.path_id,
            original_path=str(hot_file),
            cold_storage_path=str(cold_file),
            file_size=7,
            operation_type=OperationType.COPY,
            cold_storage_location_id=storage_location.id,
        )
        db_session.add(record)
        db_session.commit()

        success, error = FileThawer.thaw_file(record, db=db_session)

        assert success is True, f"Thaw failed: {error}"
        assert not cold_file.exists()
        assert hot_file.exists()

    def test_thaw_file_symlink_success(
        self, db_session, tmp_path, file_inventory_factory, storage_location
    ):
        """Test thawing a SYMLINK operation."""
        cold_dir = tmp_path / "cold"
        cold_dir.mkdir(parents=True, exist_ok=True)
        cold_file = cold_dir / "test.txt"
        cold_file.write_text("content")

        hot_dir = tmp_path / "hot"
        hot_dir.mkdir(parents=True, exist_ok=True)
        hot_file = hot_dir / "test.txt"
        hot_file.symlink_to(cold_file)

        inv = file_inventory_factory(path=str(hot_file), storage_type=StorageType.COLD)
        _wire_local_thaw_roots(
            db_session, inv, storage_location, hot_root=hot_dir, cold_root=cold_dir
        )
        record = FileRecord(
            path_id=inv.path_id,
            original_path=str(hot_file),
            cold_storage_path=str(cold_file),
            file_size=7,
            operation_type=OperationType.SYMLINK,
            cold_storage_location_id=storage_location.id,
        )
        db_session.add(record)
        db_session.commit()

        success, error = FileThawer.thaw_file(record, db=db_session)

        assert success is True, f"Thaw failed: {error}"
        assert not cold_file.exists()
        assert hot_file.exists()
        assert not hot_file.is_symlink()

    def test_thaw_file_pin_success(
        self, db_session, tmp_path, file_inventory_factory, storage_location
    ):
        """Test thawing and pinning a file."""
        hot_dir = tmp_path / "hot"
        cold_dir = tmp_path / "cold"
        hot_dir.mkdir(parents=True, exist_ok=True)
        cold_dir.mkdir(parents=True, exist_ok=True)
        cold_file = cold_dir / "cold.txt"
        cold_file.write_text("content")
        hot_file = hot_dir / "hot.txt"

        inv = file_inventory_factory(path=str(cold_file), storage_type=StorageType.COLD)
        _wire_local_thaw_roots(
            db_session, inv, storage_location, hot_root=hot_dir, cold_root=cold_dir
        )
        record = FileRecord(
            path_id=inv.path_id,
            original_path=str(hot_file),
            cold_storage_path=str(cold_file),
            file_size=7,
            operation_type=OperationType.MOVE,
            cold_storage_location_id=storage_location.id,
        )
        db_session.add(record)
        db_session.commit()

        success, error = FileThawer.thaw_file(record, pin=True, db=db_session)

        assert success is True, f"Thaw failed: {error}"
        pin = db_session.query(PinnedFile).filter(PinnedFile.file_path == str(hot_file)).first()
        assert pin is not None

    def test_thaw_file_not_found_in_cold(self, db_session, tmp_path):
        """Test error when file is missing from cold storage."""
        record = FileRecord(
            path_id=1,
            original_path="/tmp/hot.txt",
            cold_storage_path="/tmp/missing_cold.txt",
            file_size=0,
            operation_type=OperationType.MOVE
        )
        db_session.add(record)
        db_session.commit()

        success, error = FileThawer.thaw_file(record, db=db_session)

        assert success is False
        assert "not found" in error.lower()

    def test_thaw_file_encrypted_remote_backend_success(
        self, db_session, tmp_path, file_inventory_factory, storage_location, monkeypatch
    ):
        """Test encrypted thaw flow for non-local backends (e.g., S3/GDrive)."""
        from app.services.encryption_service import file_encryption_service

        hot_dir = tmp_path / "hot"
        hot_dir.mkdir(parents=True, exist_ok=True)
        hot_file = hot_dir / "remote-thaw.txt"

        storage_location.backend_type = ColdStorageBackendType.S3
        storage_location.path = "s3://bucket/archive"
        db_session.add(storage_location)
        db_session.commit()
        db_session.refresh(storage_location)

        cold_ref = "s3://bucket/archive/remote-thaw.txt.ffenc"
        inv = file_inventory_factory(
            path=cold_ref, storage_type=StorageType.COLD, is_encrypted=True
        )
        inv.cold_storage_location_id = storage_location.id
        db_session.commit()

        record = FileRecord(
            path_id=inv.path_id,
            original_path=str(hot_file),
            cold_storage_path=cold_ref,
            cold_storage_location_id=storage_location.id,
            file_size=23,
            operation_type=OperationType.MOVE,
        )
        db_session.add(record)
        db_session.commit()

        class DummyBackend:
            def backend_name(self):
                return "s3"

            def exists(self, storage_reference, location):
                _ = (storage_reference, location)
                return True

            def thaw_file(self, storage_reference, destination_path, location, operation_mode):
                _ = (storage_reference, location, operation_mode)
                temp_plain = tmp_path / "remote-plain.txt"
                temp_plain.write_text("remote encrypted payload")
                file_encryption_service.encrypt_file(db_session, temp_plain, destination_path)
                return True, None

        monkeypatch.setattr("app.services.file_thawer.get_backend", lambda _location: DummyBackend())

        success, error = FileThawer.thaw_file(record, db=db_session)

        assert success is True, f"Thaw failed: {error}"
        assert hot_file.exists()
        assert hot_file.read_text() == "remote encrypted payload"

        db_session.refresh(inv)
        assert inv.storage_type == StorageType.HOT
        assert inv.is_encrypted is False
        assert inv.file_path == str(hot_file)
