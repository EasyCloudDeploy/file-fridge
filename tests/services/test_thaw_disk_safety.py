"""Thaw disk guards, scan ordering, atime preservation, and last_played criteria."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.models import Criteria, CriterionType, FileInventory, Operator, StorageType
from app.services.criteria_matcher import CriteriaMatcher
from app.services.file_workflow_service import FileWorkflowService
from app.utils.thaw_disk_reserve import InsufficientHotDiskSpaceError, ThawHotDiskGuard


def _criterion(criterion_type: CriterionType, operator: Operator, value: str) -> Criteria:
    return Criteria(
        id=1,
        path_id=1,
        criterion_type=criterion_type,
        operator=operator,
        value=value,
        enabled=True,
    )


def test_last_played_null_does_not_match_lt(tmp_path):
    criterion = _criterion(CriterionType.LAST_PLAYED, Operator.LT, "86400")
    media = tmp_path / "movie.mkv"
    media.write_bytes(b"x")
    matches, ids = CriteriaMatcher.match_file(
        media,
        [criterion],
        last_played_at=None,
    )
    assert matches is False
    assert ids == []


def test_last_played_recent_matches_lt(tmp_path):
    criterion = _criterion(CriterionType.LAST_PLAYED, Operator.LT, "86400")
    played = datetime.now(tz=UTC) - timedelta(days=1)
    media = tmp_path / "movie.mkv"
    media.write_bytes(b"x")
    matches, _ = CriteriaMatcher.match_file(
        media,
        [criterion],
        last_played_at=played,
    )
    assert matches is True


def test_thaw_guard_serial_reservations(tmp_path, monkeypatch):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    guard = ThawHotDiskGuard()
    monkeypatch.setattr(
        "app.utils.thaw_disk_reserve.shutil.disk_usage",
        lambda _p: (10_000_000, 0, 5_000_000),
    )
    monkeypatch.setattr(
        "app.utils.thaw_disk_reserve.settings.hot_thaw_disk_safety_reserve_bytes",
        1_000_000,
    )

    first = guard.try_reserve(hot_root, 500_000)
    assert first > 0
    second = guard.try_reserve(hot_root, 500_000)
    assert second > 0
    with pytest.raises(InsufficientHotDiskSpaceError):
        guard.try_reserve(hot_root, 500_000)
    guard.acknowledge_write(hot_root, first)
    guard.acknowledge_write(hot_root, second)


def test_thaw_guard_acknowledge_allows_further_reservations(tmp_path, monkeypatch):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    guard = ThawHotDiskGuard()
    monkeypatch.setattr(
        "app.utils.thaw_disk_reserve.shutil.disk_usage",
        lambda _p: (10_000_000, 0, 5_000_000),
    )
    monkeypatch.setattr(
        "app.utils.thaw_disk_reserve.settings.hot_thaw_disk_safety_reserve_bytes",
        1_000_000,
    )

    reserved = guard.try_reserve(hot_root, 2_000_000)
    guard.acknowledge_write(hot_root, reserved)
    guard.try_reserve(hot_root, 2_000_000)


class _ImmediateExecutor:
    def __init__(self, *args, **kwargs):
        self._futures = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def submit(self, fn, *args, **kwargs):
        future = MagicMock()
        future.result = lambda: fn(*args, **kwargs)
        self._futures.append(future)
        return future


def test_freeze_phase_runs_before_thaw_batch(monkeypatch):
    service = FileWorkflowService()
    call_order: list[str] = []

    monkeypatch.setattr(
        service,
        "_scan_path",
        lambda _path, _db: {
            "to_cold": [(Path("/hot/a"), [])],
            "to_hot": [(Path("/hot/a"), Path("/cold/a"))],
            "skipped_hot": 0,
            "skipped_cold": 0,
            "total_scanned": 1,
            "inventory_updated": 0,
        },
    )
    monkeypatch.setattr(
        service,
        "_process_single_file",
        lambda *a, **k: call_order.append("freeze") or {"success": True},
    )
    monkeypatch.setattr(
        service,
        "_process_thaw_batch",
        lambda *a, **k: call_order.append("thaw") or {"moved": 0, "errors": []},
    )
    monkeypatch.setattr(
        "app.services.file_workflow_service.FileCleanup.cleanup_missing_files",
        lambda *a, **k: {"removed": 0, "errors": []},
    )
    monkeypatch.setattr(
        "app.services.file_workflow_service.FileCleanup.cleanup_duplicates",
        lambda *a, **k: {"removed": 0, "errors": []},
    )
    monkeypatch.setattr(
        "app.services.file_workflow_service.FileCleanup.cleanup_symlink_inventory_entries",
        lambda *a, **k: {"removed": 0, "errors": []},
    )
    monkeypatch.setattr(
        "app.services.file_workflow_service.FileReconciliation.reconcile_missing_symlinks",
        lambda *a, **k: {"symlinks_created": 0, "errors": []},
    )

    executor = _ImmediateExecutor()

    def executor_factory(*args, **kwargs):
        return executor

    monkeypatch.setattr("app.services.file_workflow_service.ThreadPoolExecutor", executor_factory)
    monkeypatch.setattr(
        "app.services.file_workflow_service.as_completed",
        lambda futures: list(futures),
    )

    path = MagicMock()
    path.id = 1
    path.error_message = None
    path.max_concurrent_migrations = 1
    path.last_scan_status = None
    db = MagicMock()

    with patch("app.services.file_workflow_service.scan_progress_manager") as progress:
        progress.start_scan.return_value = ("scan-1", True)
        progress.is_stop_requested.return_value = False
        service.process_path(path, db)

    assert call_order == ["freeze", "thaw"]


def test_thaw_single_file_skips_checksum_when_disk_guard_fails(monkeypatch, tmp_path):
    service = FileWorkflowService()
    hot = tmp_path / "hot"
    cold = tmp_path / "cold"
    hot.mkdir()
    cold.mkdir()
    cold_file = cold / "movie.mkv"
    cold_file.write_bytes(b"x" * 1024)

    path = MagicMock()
    path.id = 1
    path.source_path = str(hot)
    path.operation_type = MagicMock()
    path.operation_type.value = "move"

    batch_state = MagicMock()
    batch_state.is_aborted.return_value = False

    monkeypatch.setattr(
        "app.services.file_workflow_service.scan_thaw_disk_guard.try_reserve",
        MagicMock(side_effect=InsufficientHotDiskSpaceError("no space")),
    )

    checksum_mock = MagicMock()
    monkeypatch.setattr(
        "app.services.file_workflow_service.checksum_verifier.calculate_checksum",
        checksum_mock,
    )

    with patch("app.services.file_workflow_service.SessionFactory") as session_factory:
        session = MagicMock()
        session_factory.return_value = session
        session.query.return_value.filter.return_value.with_for_update.return_value.first.return_value = FileInventory(
            path_id=1,
            file_path=str(cold_file),
            storage_type=StorageType.COLD,
            file_size=1024,
            file_mtime=datetime.now(tz=UTC),
        )
        session.query.return_value.filter.return_value.order_by.return_value.first.return_value = (
            None
        )

        result = service._thaw_single_file(
            hot / "movie.mkv",
            cold_file,
            path,
            thaw_batch_state=batch_state,
            use_scan_disk_guard=True,
        )

    assert result["batch_aborted"] is True
    checksum_mock.assert_not_called()
    batch_state.abort.assert_called_once()


def test_checksum_restores_atime(tmp_path, monkeypatch):
    from app.services.checksum_verifier import checksum_verifier

    target = tmp_path / "data.bin"
    target.write_bytes(b"abc" * 1000)
    original = target.stat()
    moved_atime = original.st_atime - 3600

    def fake_open(*_args, **_kwargs):
        os.utime(target, (moved_atime, original.st_mtime))
        return target.open("rb")

    monkeypatch.setattr(
        "app.services.checksum_verifier.open_readonly_noatime",
        lambda _path: fake_open(),
    )

    checksum_verifier.calculate_checksum(target)
    after = target.stat()
    assert after.st_atime_ns == original.st_atime_ns
