import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    ColdStorageLocation,
    FileInventory,
    FileRecord,
    FileStatus,
    OperationType,
    P2PPeer,
    P2PPeerStatus,
    PinnedFile,
    RemoteSharedFileCache,
    StorageType,
)
from app.schemas import StorageType as StorageTypeSchema
from app.services.scan_progress import scan_progress_manager

# ==================================
# list_files tests (GET /api/v1/files)
# ==================================


@pytest.fixture(autouse=True)
def reset_scan_progress_manager():
    """Reset in-memory scan progress state between file router tests."""
    with scan_progress_manager._lock:
        scan_progress_manager._scans.clear()
        scan_progress_manager._scans_by_id.clear()

    yield

    with scan_progress_manager._lock:
        scan_progress_manager._scans.clear()
        scan_progress_manager._scans_by_id.clear()


def test_list_files_no_filters(authenticated_client: TestClient, file_inventory_factory, tmp_path):
    """Test basic listing of files without any filters."""
    file_inventory_factory(str(tmp_path / "file1.txt"), path_name="path1")
    file_inventory_factory(str(tmp_path / "file2.jpg"), path_name="path2")

    response = authenticated_client.get("/api/v1/files")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]
    completion = json.loads(lines[-1])

    assert metadata["type"] == "metadata"
    assert metadata["total"] == 2
    assert len(files) == 2
    assert completion["type"] == "complete"
    assert completion["count"] == 2


def test_list_files_filter_by_path_id(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test filtering files by path_id."""
    path1_file = file_inventory_factory(
        str(tmp_path / "path1" / "file.txt"), path_name="path1_data"
    )
    file_inventory_factory(str(tmp_path / "path2" / "file.txt"), path_name="path2_data")

    response = authenticated_client.get(f"/api/v1/files?path_id={path1_file.path_id}")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["file_path"] == str(path1_file.file_path)


def test_list_files_filter_by_storage_type(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test filtering files by storage_type."""
    file_inventory_factory(str(tmp_path / "hot_file.txt"), storage_type=StorageType.HOT)
    file_inventory_factory(str(tmp_path / "cold_file.txt"), storage_type=StorageType.COLD)

    response = authenticated_client.get(
        f"/api/v1/files?storage_type={StorageTypeSchema.COLD.value}"
    )
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["storage_type"] == StorageTypeSchema.COLD.value


def test_list_files_filter_by_storage_location_id(
    authenticated_client: TestClient,
    db_session: Session,
    monitored_path_factory,
    storage_location,
    tmp_path,
):
    """Test filtering cold files by a specific cold storage location."""
    hot_path = tmp_path / "hot"
    google_drive_path = tmp_path / "google_drive"
    s3_path = tmp_path / "s3_archive"
    google_drive_path.mkdir()
    s3_path.mkdir()

    storage_location.name = "Google Drive"
    storage_location.path = str(google_drive_path)
    s3_location = ColdStorageLocation(name="S3 Archive", path=str(s3_path))
    db_session.add(s3_location)
    db_session.commit()
    db_session.refresh(storage_location)
    db_session.refresh(s3_location)

    monitored_path = monitored_path_factory("Advanced Storage", str(hot_path))
    monitored_path.storage_locations.append(s3_location)
    db_session.commit()
    db_session.refresh(monitored_path)

    now = datetime.now(timezone.utc)
    google_drive_file = FileInventory(
        path_id=monitored_path.id,
        file_path=str(google_drive_path / "drive_file.txt"),
        file_size=128,
        file_mtime=now,
        last_seen=now,
        status=FileStatus.ACTIVE,
        storage_type=StorageType.COLD,
        cold_storage_location_id=storage_location.id,
    )
    s3_file = FileInventory(
        path_id=monitored_path.id,
        file_path=str(s3_path / "s3_file.txt"),
        file_size=256,
        file_mtime=now,
        last_seen=now,
        status=FileStatus.ACTIVE,
        storage_type=StorageType.COLD,
        cold_storage_location_id=s3_location.id,
    )
    db_session.add_all([google_drive_file, s3_file])
    db_session.commit()

    response = authenticated_client.get(f"/api/v1/files?storage_location_id={s3_location.id}")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert metadata["filters"]["storage_location_id"] == s3_location.id
    assert len(files) == 1
    assert files[0]["id"] == s3_file.id
    assert files[0]["storage_location"]["id"] == s3_location.id
    assert files[0]["storage_location_name"] == "S3 Archive"


def test_list_files_includes_peer_availability_hints(
    authenticated_client: TestClient, db_session: Session, file_inventory_factory, tmp_path
):
    local_file = file_inventory_factory(
        str(tmp_path / "shared.bin"),
        path_name="shared_path",
        checksum="shared-checksum-123",
    )
    peer = P2PPeer(
        peer_name="Site B",
        peer_id="site-b-peer",
        host="10.0.0.2",
        port=8000,
        status=P2PPeerStatus.CONNECTED,
        psk_hash="x" * 64,
    )
    db_session.add(peer)
    db_session.flush()
    db_session.add(
        RemoteSharedFileCache(
            peer_id=peer.id,
            remote_file_id="remote-shared-1",
            path_id=local_file.path_id,
            file_path=str(tmp_path / "shared.bin"),
            display_file_path=str(tmp_path / "shared.bin"),
            storage_type=StorageType.HOT,
            file_size=123,
            checksum="shared-checksum-123",
            path_name="shared_path",
        )
    )
    db_session.commit()

    response = authenticated_client.get("/api/v1/files")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]
    local_rows = [row for row in files if row.get("id") == local_file.id]
    remote_rows = [row for row in files if row.get("is_remote")]
    local_peer_name = settings.instance_name or "Local node"
    assert metadata["total"] == 1
    assert len(local_rows) == 1
    assert len(remote_rows) == 0
    assert local_rows[0]["also_available_on_peer_count"] == 2
    assert local_peer_name in local_rows[0]["also_available_on_peers"]
    assert "Site B" in local_rows[0]["also_available_on_peers"]


def test_list_files_deduplicates_remote_files_by_checksum(
    authenticated_client: TestClient, db_session: Session, file_inventory_factory, tmp_path
):
    local_file = file_inventory_factory(
        str(tmp_path / "report.pdf"),
        path_name="reports",
        checksum="same-hash-on-two-peers",
    )
    peer_a = P2PPeer(
        peer_name="Site A",
        peer_id="site-a-peer",
        host="10.0.0.10",
        port=9101,
        status=P2PPeerStatus.CONNECTED,
        psk_hash="a" * 64,
    )
    peer_b = P2PPeer(
        peer_name="Site B",
        peer_id="site-b-peer",
        host="10.0.0.11",
        port=9102,
        status=P2PPeerStatus.CONNECTED,
        psk_hash="a" * 64,
    )
    db_session.add_all([peer_a, peer_b])
    db_session.flush()
    db_session.add_all(
        [
            RemoteSharedFileCache(
                peer_id=peer_a.id,
                remote_file_id="remote-file-a",
                path_id=local_file.path_id,
                file_path=str(tmp_path / "report.pdf"),
                display_file_path=str(tmp_path / "report.pdf"),
                storage_type=StorageType.HOT,
                file_size=512,
                checksum="same-hash-on-two-peers",
                path_name="reports",
            ),
            RemoteSharedFileCache(
                peer_id=peer_b.id,
                remote_file_id="remote-file-b",
                path_id=local_file.path_id,
                file_path=str(tmp_path / "report.pdf"),
                display_file_path=str(tmp_path / "report.pdf"),
                storage_type=StorageType.HOT,
                file_size=512,
                checksum="same-hash-on-two-peers",
                path_name="reports",
            ),
        ]
    )
    db_session.commit()

    response = authenticated_client.get("/api/v1/files")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    rows = [json.loads(line)["data"] for line in lines[1:-1]]
    remote_rows = [row for row in rows if row.get("is_remote")]
    local_rows = [row for row in rows if not row.get("is_remote")]
    local_peer_name = settings.instance_name or "Local node"

    assert metadata["total"] == 1
    assert len(remote_rows) == 0
    assert len(local_rows) == 1
    assert local_rows[0]["also_available_on_peer_count"] == 3
    assert set(local_rows[0]["also_available_on_peers"]) == {"Site A", "Site B", local_peer_name}


def test_list_files_sort_by_storage_location(
    authenticated_client: TestClient,
    db_session: Session,
    monitored_path_factory,
    storage_location,
    tmp_path,
):
    """Test sorting cold files by cold storage location name."""
    hot_path = tmp_path / "hot"
    google_drive_path = tmp_path / "google_drive"
    s3_path = tmp_path / "s3_archive"
    google_drive_path.mkdir()
    s3_path.mkdir()

    storage_location.name = "Google Drive"
    storage_location.path = str(google_drive_path)
    s3_location = ColdStorageLocation(name="S3 Archive", path=str(s3_path))
    db_session.add(s3_location)
    db_session.commit()
    db_session.refresh(storage_location)
    db_session.refresh(s3_location)

    monitored_path = monitored_path_factory("Sortable Storage", str(hot_path))
    monitored_path.storage_locations.append(s3_location)
    db_session.commit()
    db_session.refresh(monitored_path)

    now = datetime.now(timezone.utc)
    s3_file = FileInventory(
        path_id=monitored_path.id,
        file_path=str(s3_path / "s3_file.txt"),
        file_size=256,
        file_mtime=now,
        last_seen=now,
        status=FileStatus.ACTIVE,
        storage_type=StorageType.COLD,
        cold_storage_location_id=s3_location.id,
    )
    google_drive_file = FileInventory(
        path_id=monitored_path.id,
        file_path=str(google_drive_path / "drive_file.txt"),
        file_size=128,
        file_mtime=now,
        last_seen=now,
        status=FileStatus.ACTIVE,
        storage_type=StorageType.COLD,
        cold_storage_location_id=storage_location.id,
    )
    db_session.add_all([s3_file, google_drive_file])
    db_session.commit()

    response = authenticated_client.get(
        "/api/v1/files?storage_type=cold&sort_by=storage_location&sort_order=asc"
    )
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert [file["storage_location_name"] for file in files] == ["Google Drive", "S3 Archive"]


def test_list_files_uses_original_path_as_display_path_for_remote_storage_reference(
    authenticated_client: TestClient,
    db_session: Session,
    monitored_path_factory,
    storage_location,
    tmp_path,
):
    """Remote cold storage references should still show the user's original file path."""
    hot_path = tmp_path / "hot"
    hot_path.mkdir()
    monitored_path = monitored_path_factory("Remote Display", str(hot_path))
    storage_location.path = "file_fridge"
    db_session.commit()
    db_session.refresh(storage_location)

    original_path = str(hot_path / "Quarterly Report.pdf")
    storage_reference = "gdrive://file_fridge/1UQlTBZ5WrNECHgs4PtrSZLl8MD6kC3a2"
    now = datetime.now(timezone.utc)
    inventory = FileInventory(
        path_id=monitored_path.id,
        file_path=storage_reference,
        file_size=1024,
        file_mtime=now,
        last_seen=now,
        status=FileStatus.ACTIVE,
        storage_type=StorageType.COLD,
        cold_storage_location_id=storage_location.id,
        is_encrypted=True,
    )
    record = FileRecord(
        path_id=monitored_path.id,
        original_path=original_path,
        cold_storage_path=storage_reference,
        cold_storage_location_id=storage_location.id,
        file_size=1024,
        operation_type=OperationType.MOVE,
        criteria_matched="manual_freeze",
    )
    db_session.add_all([inventory, record])
    db_session.commit()

    response = authenticated_client.get("/api/v1/files?storage_type=cold")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1]]
    file_data = next(file for file in files if file["id"] == inventory.id)

    assert file_data["file_path"] == storage_reference
    assert file_data["display_file_path"] == original_path
    assert file_data["original_file_path"] == original_path
    assert file_data["storage_reference"] == storage_reference


def test_list_files_filter_by_file_status(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test filtering files by status."""
    file_inventory_factory(str(tmp_path / "active.txt"), status=FileStatus.ACTIVE)
    file_inventory_factory(str(tmp_path / "migrating.txt"), status=FileStatus.MIGRATING)

    response = authenticated_client.get(f"/api/v1/files?status={FileStatus.MIGRATING.value}")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["status"] == FileStatus.MIGRATING.value


def test_list_files_includes_destination_path_for_live_freeze(
    authenticated_client: TestClient,
    db_session: Session,
    monitored_path_factory,
    storage_location,
    tmp_path,
):
    """Test /files exposes the live cold destination path for in-flight freezes."""
    hot_path = tmp_path / "hot"
    cold_path = tmp_path / "cold"
    hot_path.mkdir()
    cold_path.mkdir()

    storage_location.path = str(cold_path)
    monitored_path = monitored_path_factory("FreezePath", str(hot_path))
    db_session.commit()
    db_session.refresh(monitored_path)
    db_session.refresh(storage_location)

    source_file = hot_path / "freeze-me.bin"
    source_file.write_text("content")
    destination_file = cold_path / source_file.name

    inventory = FileInventory(
        path_id=monitored_path.id,
        file_path=str(source_file),
        file_size=source_file.stat().st_size,
        file_mtime=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
        status=FileStatus.MIGRATING,
        storage_type=StorageType.HOT,
    )
    db_session.add(inventory)
    db_session.commit()

    scan_progress_manager.start_scan(monitored_path.id, total_files=1)
    operation_id = scan_progress_manager.start_file_operation(
        monitored_path.id,
        source_file.name,
        "move_to_cold",
        inventory.file_size,
        file_path=str(source_file),
        destination_path=str(destination_file),
    )
    scan_progress_manager.update_file_progress(monitored_path.id, operation_id, 3)

    response = authenticated_client.get("/api/v1/files?status=migrating")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1]]
    migrating_file = next(file for file in files if file["file_path"] == str(source_file))
    assert migrating_file["destination_path"] == str(destination_file)


def test_list_files_includes_destination_path_for_live_thaw(
    authenticated_client: TestClient,
    db_session: Session,
    monitored_path_factory,
    storage_location,
    tmp_path,
):
    """Test /files exposes the live hot destination path for in-flight thaws."""
    hot_path = tmp_path / "hot"
    cold_path = tmp_path / "cold"
    hot_path.mkdir()
    cold_path.mkdir()

    storage_location.path = str(cold_path)
    monitored_path = monitored_path_factory("ThawPath", str(hot_path))
    db_session.commit()
    db_session.refresh(monitored_path)
    db_session.refresh(storage_location)

    source_file = cold_path / "thaw-me.bin"
    source_file.write_text("content")
    destination_file = hot_path / source_file.name

    inventory = FileInventory(
        path_id=monitored_path.id,
        file_path=str(source_file),
        file_size=source_file.stat().st_size,
        file_mtime=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
        status=FileStatus.MIGRATING,
        storage_type=StorageType.COLD,
        cold_storage_location_id=storage_location.id,
    )
    db_session.add(inventory)
    db_session.commit()

    scan_progress_manager.start_scan(monitored_path.id, total_files=1)
    operation_id = scan_progress_manager.start_file_operation(
        monitored_path.id,
        source_file.name,
        "move_to_hot",
        inventory.file_size,
        file_path=str(source_file),
        destination_path=str(destination_file),
    )
    scan_progress_manager.update_file_progress(monitored_path.id, operation_id, 3)

    response = authenticated_client.get("/api/v1/files?status=migrating")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1]]
    migrating_file = next(file for file in files if file["file_path"] == str(source_file))
    assert migrating_file["destination_path"] == str(destination_file)


def test_list_files_filter_by_search(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test searching files by part of their path."""
    file_inventory_factory(str(tmp_path / "document.pdf"))
    file_inventory_factory(str(tmp_path / "image.jpg"))

    response = authenticated_client.get("/api/v1/files?search=doc")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert "document" in files[0]["file_path"]


def test_list_files_filter_by_extension(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test filtering files by extension."""
    file_inventory_factory(str(tmp_path / "file1.txt"), file_extension=".txt")
    file_inventory_factory(str(tmp_path / "file2.jpg"), file_extension=".jpg")

    response = authenticated_client.get("/api/v1/files?extension=.jpg")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["file_extension"] == ".jpg"


def test_list_files_filter_by_mime_type(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test filtering files by MIME type."""
    file_inventory_factory(str(tmp_path / "file1.txt"), mime_type="text/plain")
    file_inventory_factory(str(tmp_path / "file2.jpg"), mime_type="image/jpeg")

    response = authenticated_client.get("/api/v1/files?mime_type=image")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["mime_type"] == "image/jpeg"


def test_list_files_filter_by_has_checksum(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test filtering files by presence of checksum."""
    file_inventory_factory(str(tmp_path / "file1.txt"), checksum="abc")
    file_inventory_factory(str(tmp_path / "file2.txt"), checksum=None)

    response = authenticated_client.get("/api/v1/files?has_checksum=true")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["checksum"] == "abc"

    response = authenticated_client.get("/api/v1/files?has_checksum=false")
    assert response.status_code == 200

    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1]]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["checksum"] is None


@patch("app.services.file_mover.FileMover.move_file")
def test_move_file_success(mock_move_file, authenticated_client: TestClient, tmp_path):
    """Test successful on-demand file move."""
    source_path = tmp_path / "source.txt"
    source_path.write_text("test content")
    destination_path = tmp_path / "dest.txt"

    mock_move_file.return_value = (True, None)

    response = authenticated_client.post(
        "/api/v1/files/move",
        json={
            "source_path": str(source_path),
            "destination_path": str(destination_path),
            "operation_type": "move",
        },
    )
    assert response.status_code == 202
    assert response.json()["message"] == "File moved successfully"
    mock_move_file.assert_called_once()


def test_browse_files_success(authenticated_client: TestClient, tmp_path, monitored_path_factory):
    """Test browsing files in an allowed directory."""
    monitored_path = monitored_path_factory("BrowsePath", str(tmp_path / "browse"))
    (Path(monitored_path.source_path) / "subdir").mkdir()
    (Path(monitored_path.source_path) / "test.txt").touch()

    response = authenticated_client.get(
        f"/api/v1/files/browse?directory={monitored_path.source_path}"
    )
    assert response.status_code == 200
    data = response.json()
    assert data["directory"] == monitored_path.source_path
    assert any(f["name"] == "test.txt" for f in data["files"])
    assert any(d["name"] == "subdir" for d in data["directories"])


@patch("app.services.file_thawer.FileThawer.thaw_file")
def test_thaw_file_success(
    mock_thaw_file, authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test successful thaw of a file."""
    cold_file = file_inventory_factory(
        str(tmp_path / "cold_file.txt"), storage_type=StorageType.COLD
    )

    # We need a corresponding FileRecord for the endpoint to find
    file_record = FileRecord(
        original_path=str(tmp_path / "hot_location" / "cold_file.txt"),
        cold_storage_path=str(cold_file.file_path),
        file_size=cold_file.file_size,
        operation_type=OperationType.MOVE,
    )
    db_session.add(file_record)
    db_session.commit()

    mock_thaw_file.return_value = (True, None)

    response = authenticated_client.post(f"/api/v1/files/thaw/{cold_file.id}")
    assert response.status_code == 200
    assert response.json()["message"] == "File thawed successfully"
    mock_thaw_file.assert_called_once()


def test_thaw_file_already_in_progress(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Second thaw attempt should be blocked while the file is already migrating."""
    cold_file = file_inventory_factory(
        str(tmp_path / "cold_in_progress.txt"),
        storage_type=StorageType.COLD,
        status=FileStatus.MIGRATING,
    )

    response = authenticated_client.post(f"/api/v1/files/thaw/{cold_file.id}")
    assert response.status_code == 409
    assert "already in progress" in response.json()["detail"].lower()


@patch("app.services.file_freezer.FileFreezer.freeze_file")
def test_freeze_file_success(
    mock_freeze_file,
    authenticated_client: TestClient,
    file_inventory_factory,
    storage_location,
    tmp_path,
):
    """Test successful freeze of a file."""
    hot_file = file_inventory_factory(str(tmp_path / "hot_file.txt"), storage_type=StorageType.HOT)

    mock_freeze_file.return_value = (True, None, "/tmp/cold_path/hot_file.txt")

    response = authenticated_client.post(
        f"/api/v1/files/freeze/{hot_file.id}?storage_location_id={storage_location.id}"
    )
    assert response.status_code == 200
    assert "File frozen successfully" in response.json()["message"]
    mock_freeze_file.assert_called_once()


def test_get_freeze_options(
    authenticated_client: TestClient, file_inventory_factory, storage_location, tmp_path
):
    """Test retrieving freeze options for a file."""
    hot_file = file_inventory_factory(str(tmp_path / "hot_file.txt"), storage_type=StorageType.HOT)

    response = authenticated_client.get(f"/api/v1/files/freeze/{hot_file.id}/options")
    assert response.status_code == 200
    data = response.json()
    assert data["inventory_id"] == hot_file.id
    assert data["can_freeze"] is True
    assert len(data["available_locations"]) == 1
    assert data["available_locations"][0]["id"] == storage_location.id


@patch("app.services.relocation_manager.relocation_manager.create_task")
def test_relocate_file_success(
    mock_create_task,
    authenticated_client: TestClient,
    db_session,
    storage_location,
    monitored_path_factory,
    tmp_path,
):
    """Test successful relocation of a file."""
    monitored_path = monitored_path_factory("RelocatePath", str(tmp_path / "relocate_hot"))
    cold_loc1 = storage_location  # Use the default fixture
    cold_loc2 = ColdStorageLocation(name="Cold Loc 2", path=str(tmp_path / "cold2"))
    monitored_path.storage_locations.append(cold_loc2)
    db_session.add(cold_loc2)
    db_session.commit()
    db_session.refresh(cold_loc2)
    Path(cold_loc2.path).mkdir(exist_ok=True, parents=True)

    # Create the cold file directly using the monitored_path that has both storage locations
    cold_file_path = str(Path(cold_loc1.path) / "relocate_file.txt")
    Path(cold_file_path).touch()
    from datetime import datetime, timezone

    cold_file = FileInventory(
        path_id=monitored_path.id,
        file_path=cold_file_path,
        file_size=1024,
        file_mtime=datetime.now(timezone.utc),
        storage_type=StorageType.COLD,
        cold_storage_location_id=cold_loc1.id,
    )
    db_session.add(cold_file)
    db_session.commit()
    db_session.refresh(cold_file)

    mock_create_task.return_value = "relocation_task_id_123"

    response = authenticated_client.post(
        f"/api/v1/files/relocate/{cold_file.id}",
        json={"target_storage_location_id": cold_loc2.id},
    )
    assert response.status_code == 202
    assert response.json()["task_id"] == "relocation_task_id_123"
    mock_create_task.assert_called_once()


@patch("app.services.relocation_manager.relocation_manager.create_task")
def test_bulk_relocate_files_success(
    mock_create_task,
    authenticated_client: TestClient,
    db_session,
    storage_location,
    monitored_path_factory,
    tmp_path,
):
    """Test successful bulk relocation of cold storage files."""
    monitored_path = monitored_path_factory("BulkRelocatePath", str(tmp_path / "bulk_relocate_hot"))
    cold_loc1 = storage_location
    cold_loc2 = ColdStorageLocation(name="Bulk Cold Loc 2", path=str(tmp_path / "bulk_cold2"))
    monitored_path.storage_locations.append(cold_loc2)
    db_session.add(cold_loc2)
    db_session.commit()
    db_session.refresh(cold_loc2)
    Path(cold_loc2.path).mkdir(exist_ok=True, parents=True)

    cold_files = []
    for index in range(2):
        cold_file_path = str(Path(cold_loc1.path) / f"bulk_relocate_file_{index}.txt")
        Path(cold_file_path).touch()
        cold_file = FileInventory(
            path_id=monitored_path.id,
            file_path=cold_file_path,
            file_size=1024,
            file_mtime=datetime.now(timezone.utc),
            storage_type=StorageType.COLD,
            cold_storage_location_id=cold_loc1.id,
        )
        db_session.add(cold_file)
        cold_files.append(cold_file)
    db_session.commit()
    for cold_file in cold_files:
        db_session.refresh(cold_file)
    cold_file_ids = [cold_file.id for cold_file in cold_files]

    mock_create_task.side_effect = ["bulk_task_1", "bulk_task_2"]

    response = authenticated_client.post(
        "/api/v1/files/bulk/relocate",
        json={
            "file_ids": cold_file_ids,
            "target_storage_location_id": cold_loc2.id,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert data["successful"] == 2
    assert data["failed"] == 0
    assert mock_create_task.call_count == 2

    db_session.expire_all()
    statuses = [
        db_session.query(FileInventory).filter(FileInventory.id == cold_file_id).first().status
        for cold_file_id in cold_file_ids
    ]
    assert statuses == [FileStatus.MIGRATING, FileStatus.MIGRATING]


@patch("app.services.metadata_backfill.MetadataBackfillService.backfill_all")
@patch("app.services.metadata_backfill.MetadataBackfillService.__init__", return_value=None)
def test_metadata_backfill(mock_init, mock_backfill_all, authenticated_client: TestClient):
    """Test triggering metadata backfill."""
    mock_backfill_all.return_value = {"processed": 10, "updated": 5, "errors": 0}

    response = authenticated_client.post("/api/v1/files/metadata/backfill")
    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["processed"] == 10
    mock_init.assert_called_once()
    mock_backfill_all.assert_called_once_with(batch_size=100, compute_checksum=True)


def test_pin_file_success(
    authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test pinning a file."""
    file_to_pin = file_inventory_factory(str(tmp_path / "pin_me.txt"))

    response = authenticated_client.post(f"/api/v1/files/{file_to_pin.id}/pin")
    assert response.status_code == 200
    assert response.json()["is_pinned"] is True

    # Verify in DB using the test session
    db_session.expire_all()
    pinned = (
        db_session.query(PinnedFile).filter(PinnedFile.file_path == file_to_pin.file_path).first()
    )
    assert pinned is not None


def test_unpin_file_success(
    authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test unpinning a file."""
    file_to_unpin = file_inventory_factory(str(tmp_path / "unpin_me.txt"), is_pinned=True)

    response = authenticated_client.delete(f"/api/v1/files/{file_to_unpin.id}/pin")
    assert response.status_code == 200
    assert response.json()["is_pinned"] is False

    # Verify in DB using the test session
    db_session.expire_all()
    pinned = (
        db_session.query(PinnedFile).filter(PinnedFile.file_path == file_to_unpin.file_path).first()
    )
    assert pinned is None


@patch("app.services.file_thawer.FileThawer.thaw_file", return_value=(True, None))
def test_bulk_thaw_files(
    mock_thaw_file, authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test bulk thawing of files."""
    file1 = file_inventory_factory(str(tmp_path / "bulk_cold_1.txt"), storage_type=StorageType.COLD)
    file2 = file_inventory_factory(str(tmp_path / "bulk_cold_2.txt"), storage_type=StorageType.COLD)

    # Create FileRecord entries required by the bulk thaw endpoint
    for f in (file1, file2):
        record = FileRecord(
            original_path=str(tmp_path / "hot" / Path(f.file_path).name),
            cold_storage_path=f.file_path,
            file_size=f.file_size,
            operation_type=OperationType.MOVE,
        )
        db_session.add(record)
    db_session.commit()

    response = authenticated_client.post(
        "/api/v1/files/bulk/thaw",
        json={"file_ids": [file1.id, file2.id]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["successful"] == 2
    assert data["failed"] == 0
    assert mock_thaw_file.call_count == 2


@patch("app.services.file_freezer.FileFreezer.freeze_file", return_value=(True, None, "/cold/path"))
def test_bulk_freeze_files(
    mock_freeze_file,
    authenticated_client: TestClient,
    file_inventory_factory,
    storage_location,
    tmp_path,
):
    """Test bulk freezing of files."""
    file1 = file_inventory_factory(str(tmp_path / "bulk_hot_1.txt"), storage_type=StorageType.HOT)
    file2 = file_inventory_factory(str(tmp_path / "bulk_hot_2.txt"), storage_type=StorageType.HOT)

    response = authenticated_client.post(
        "/api/v1/files/bulk/freeze",
        json={"file_ids": [file1.id, file2.id], "storage_location_id": storage_location.id},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["successful"] == 2
    assert data["failed"] == 0
    assert mock_freeze_file.call_count == 2


def test_bulk_pin_files(
    authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test bulk pinning of files."""
    file1 = file_inventory_factory(str(tmp_path / "bulk_pin_1.txt"))
    file2 = file_inventory_factory(str(tmp_path / "bulk_pin_2.txt"))

    response = authenticated_client.post(
        "/api/v1/files/bulk/pin",
        json={"file_ids": [file1.id, file2.id]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["successful"] == 2
    assert data["failed"] == 0

    # Verify in DB using the test session
    db_session.expire_all()
    pinned_count = (
        db_session.query(PinnedFile)
        .filter(PinnedFile.file_path.in_([str(file1.file_path), str(file2.file_path)]))
        .count()
    )
    assert pinned_count == 2


def test_bulk_unpin_files(
    authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test bulk unpinning of files."""
    file1 = file_inventory_factory(str(tmp_path / "bulk_unpin_1.txt"), is_pinned=True)
    file2 = file_inventory_factory(str(tmp_path / "bulk_unpin_2.txt"), is_pinned=True)

    response = authenticated_client.post(
        "/api/v1/files/bulk/unpin",
        json={"file_ids": [file1.id, file2.id]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["successful"] == 2
    assert data["failed"] == 0

    # Verify in DB using the test session
    db_session.expire_all()
    pinned_count = (
        db_session.query(PinnedFile)
        .filter(PinnedFile.file_path.in_([str(file1.file_path), str(file2.file_path)]))
        .count()
    )
    assert pinned_count == 0


def test_list_files_pagination(authenticated_client: TestClient, file_inventory_factory, tmp_path):
    """Test cursor-based pagination for files."""
    for i in range(15):  # Need more than 10 for pagination
        file_inventory_factory(str(tmp_path / f"file{i}.txt"), path_name=f"pagination_p{i}")

    # Get first page
    response = authenticated_client.get("/api/v1/files?page_size=10")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    assert metadata["has_more"] is True
    assert "next_cursor" in metadata

    # Get second page
    cursor = metadata["next_cursor"]
    response = authenticated_client.get(f"/api/v1/files?page_size=10&cursor={cursor}")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    metadata2 = json.loads(lines[0])
    assert metadata2["total"] == 15


def test_list_files_filter_by_tags(
    authenticated_client: TestClient, file_inventory_factory, create_tag, db_session
):
    """Test filtering files by associated tags."""
    tag = create_tag("Filter Tag")
    inv = file_inventory_factory(path="/tmp/tagged_filter.txt")
    from app.models import FileTag

    db_session.add(FileTag(file_id=inv.id, tag_id=tag.id))
    db_session.commit()

    # Other untagged file
    file_inventory_factory(path="/tmp/untagged_filter.txt", path_name="p_untagged")

    response = authenticated_client.get(f"/api/v1/files?tag_ids={tag.id}")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    assert metadata["total"] == 1

    files = [json.loads(line)["data"] for line in lines[1:-1]]
    assert files[0]["id"] == inv.id


def test_get_relocate_tasks(authenticated_client: TestClient, monkeypatch):
    """Test listing relocation tasks."""
    from app.services.relocation_manager import relocation_manager

    monkeypatch.setattr(relocation_manager, "get_recent_tasks", lambda limit: [])

    response = authenticated_client.get("/api/v1/files/relocate/tasks")
    assert response.status_code == 200
    assert response.json()["tasks"] == []


def test_get_relocate_status_not_found(authenticated_client: TestClient):
    """Test getting relocation status for file without task."""
    response = authenticated_client.get("/api/v1/files/relocate/12345/status")
    assert response.status_code == 200
    assert response.json()["task"] is None


def test_list_files_invalid_params(authenticated_client: TestClient):
    """Test list_files with invalid query parameters."""
    # Negative size
    assert authenticated_client.get("/api/v1/files?min_size=-1").status_code == 400
    # min > max size
    assert authenticated_client.get("/api/v1/files?min_size=100&max_size=50").status_code == 400
    # min > max mtime
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=1)
    from urllib.parse import quote

    now_str = quote(now.isoformat())
    old_str = quote(old.isoformat())
    assert (
        authenticated_client.get(
            f"/api/v1/files?min_mtime={now_str}&max_mtime={old_str}"
        ).status_code
        == 400
    )
    # Invalid tag_ids (not integers) - this one returns a streamed error JSON
    response = authenticated_client.get("/api/v1/files?tag_ids=abc")
    assert response.status_code == 200
    assert "Invalid tag_ids format" in response.text


def test_list_files_local_only_and_remote_only(
    authenticated_client: TestClient, db_session: Session, file_inventory_factory, tmp_path
):
    """Test local_only and remote_only filters in file listing."""
    # Create a local file
    local_file = file_inventory_factory(
        str(tmp_path / "local.txt"),
        path_name="local_path",
        checksum="local-checksum",
    )

    # Create a remote P2P peer and a remote cached file
    peer = P2PPeer(
        peer_name="Site C",
        peer_id="site-c-peer",
        host="10.0.0.3",
        port=8000,
        status=P2PPeerStatus.CONNECTED,
        psk_hash="z" * 64,
    )
    db_session.add(peer)
    db_session.flush()
    remote_row = RemoteSharedFileCache(
        peer_id=peer.id,
        remote_file_id="remote-2",
        path_id=local_file.path_id,
        file_path="/remote/data/remote.mkv",
        display_file_path="/remote/data/remote.mkv",
        storage_type=StorageType.HOT,
        file_size=555,
        checksum="remote-checksum",
        path_name="remote_path",
    )
    db_session.add(remote_row)
    db_session.commit()
    remote_row_id = remote_row.id

    # Query with local_only=true
    response = authenticated_client.get("/api/v1/files?local_only=true")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1] if json.loads(line).get("type") == "file"]
    assert len(files) == 1
    assert files[0]["id"] == local_file.id
    assert files[0].get("is_remote") is not True

    # Query with remote_only=true
    response = authenticated_client.get("/api/v1/files?remote_only=true")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1] if json.loads(line).get("type") == "file"]
    assert len(files) == 1
    assert files[0]["id"] == f"remote-{remote_row_id}"
    assert files[0].get("is_remote") is True


def test_list_files_google_search_syntax(
    authenticated_client: TestClient, file_inventory_factory, tmp_path
):
    """Test Google-style search operators in files listing."""
    # Create files with different extensions, sizes, and keywords
    file_inventory_factory(str(tmp_path / "Quarterly_Report_Draft.pdf"), file_extension=".pdf", size=100)
    file_inventory_factory(str(tmp_path / "Quarterly_Report_Final.pdf"), file_extension=".pdf", size=5000000) # 5MB
    file_inventory_factory(str(tmp_path / "Report_Final.docx"), file_extension=".docx", size=1000)


    # 1. Search with ext operator and exclusion: "Report" ext:pdf -Draft
    response = authenticated_client.get("/api/v1/files?search=Report+ext:pdf+-Draft")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1] if json.loads(line).get("type") == "file"]
    # Should only match Quarterly_Report_Final.pdf (has "Report", extension pdf, does not contain "Draft")
    assert len(files) == 1
    assert "Quarterly_Report_Final.pdf" in files[0]["file_path"]

    # 2. Search with size operator: size:>1mb
    response = authenticated_client.get("/api/v1/files?search=size:>1mb")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1] if json.loads(line).get("type") == "file"]
    # Should only match Quarterly_Report_Final.pdf (5MB > 1MB)
    assert len(files) == 1
    assert "Quarterly_Report_Final.pdf" in files[0]["file_path"]

    # 3. Search with exact phrase
    file_inventory_factory(str(tmp_path / "Quarterly Report Final.pdf"), file_extension=".pdf")
    response = authenticated_client.get('/api/v1/files?search="Quarterly+Report"')
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1] if json.loads(line).get("type") == "file"]
    assert len(files) == 1
    assert "Quarterly Report Final.pdf" in files[0]["file_path"]


def test_bulk_delete_files(
    authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test bulk deleting/cleaning up files."""
    file1 = file_inventory_factory(str(tmp_path / "bulk_del_1.txt"))
    file2 = file_inventory_factory(str(tmp_path / "bulk_del_2.txt"))

    # Add matching FileRecord for file1 to test FileRecord cleanup too
    record1 = FileRecord(
        original_path=str(file1.file_path),
        cold_storage_path=str(file1.file_path),
        file_size=file1.file_size,
        operation_type=OperationType.MOVE,
    )
    db_session.add(record1)
    db_session.commit()

    response = authenticated_client.post(
        "/api/v1/files/bulk/delete",
        json={"file_ids": [file1.id, file2.id]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["successful"] == 2
    assert data["failed"] == 0

    # Verify both deleted from DB
    db_session.expire_all()
    assert db_session.query(FileInventory).filter(FileInventory.id.in_([file1.id, file2.id])).count() == 0
    assert db_session.query(FileRecord).filter(FileRecord.id == record1.id).count() == 0


def test_list_files_filter_by_missing_cold(
    authenticated_client: TestClient, file_inventory_factory, db_session, tmp_path
):
    """Test filtering by status=missing_cold."""
    # 1. Hot missing file (cold_storage_location_id = None)
    file_inventory_factory(str(tmp_path / "hot_missing.txt"), status=FileStatus.MISSING)

    # 2. Cold missing file (cold_storage_location_id is not None)
    location = ColdStorageLocation(name="GDrive Test", path="file_fridge")
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    cold_missing = file_inventory_factory(
        str(tmp_path / "cold_missing.txt"),
        status=FileStatus.MISSING,
        cold_storage_location_id=location.id,
    )

    response = authenticated_client.get("/api/v1/files?status=missing_cold")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    metadata = json.loads(lines[0])
    files = [json.loads(line)["data"] for line in lines[1:-1] if json.loads(line).get("type") == "file"]

    assert metadata["total"] == 1
    assert len(files) == 1
    assert files[0]["id"] == cold_missing.id


def test_list_files_includes_last_played_at_and_plex_fields(
    authenticated_client: TestClient, file_inventory_factory, tmp_path, db_session: Session
):
    played_at = datetime(2025, 6, 15, 12, 0, 0)
    plex_added = datetime(2024, 1, 2, 8, 30, 0)
    inv = file_inventory_factory(str(tmp_path / "plex-movie.mkv"))
    inv.last_played_at = played_at
    inv.plex_added_at = plex_added
    inv.plex_view_count = 7
    inv.plex_on_deck = True
    inv.plex_keep_hot = True
    db_session.commit()

    response = authenticated_client.get("/api/v1/files")
    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    files = [json.loads(line)["data"] for line in lines[1:-1]]
    row = next(f for f in files if f["id"] == inv.id)
    assert row["last_played_at"] == played_at.isoformat()
    assert row["plex_added_at"] == plex_added.isoformat()
    assert row["plex_view_count"] == 7
    assert row["plex_on_deck"] is True
    assert row["plex_keep_hot"] is True


def test_file_details_includes_last_played_at(
    authenticated_client: TestClient, file_inventory_factory, tmp_path, db_session: Session
):
    played_at = datetime(2025, 3, 1, 18, 45, 0)
    inv = file_inventory_factory(str(tmp_path / "details-played.mkv"))
    inv.last_played_at = played_at
    db_session.commit()

    response = authenticated_client.get(f"/api/v1/files/details/{inv.id}")
    assert response.status_code == 200
    file_data = response.json()["file"]
    assert file_data["last_played_at"] == played_at.isoformat()
    assert "plex_on_deck" in file_data
    assert "plex_keep_hot" in file_data






