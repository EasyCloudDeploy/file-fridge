"""Regression: playback thaw must not deadlock scan progress when no scan exists."""

import threading
import time

import pytest

from app.services.scan_progress import ScanProgressManager


@pytest.mark.unit
def test_start_file_operation_without_prior_scan_does_not_deadlock():
    manager = ScanProgressManager()
    errors: list[BaseException] = []

    def worker():
        try:
            manager.start_file_operation(
                path_id=4242,
                file_name="movie.mkv",
                operation="move_to_hot",
                file_size=1024,
                file_path="/cold/movie.mkv",
                destination_path="/hot/movie.mkv",
            )
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=3.0)
    assert not thread.is_alive(), "start_file_operation deadlocked"
    assert errors == []
    assert manager.is_scan_running(4242) is True
    time.sleep(0.01)
