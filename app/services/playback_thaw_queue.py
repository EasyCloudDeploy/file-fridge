"""Deduplicated background execution for playback-triggered thaws."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.config import settings
from app.utils.playback_paths import normalize_path_key

logger = logging.getLogger(__name__)


class PlaybackThawQueue:
    """Ensures bounded, deduplicated background thaws (one in-flight task per cold path)."""

    def __init__(self, *, max_workers: int | None = None, max_pending: int | None = None) -> None:
        worker_count = (
            max_workers if max_workers is not None else settings.playback_webhook_max_workers
        )
        self._max_pending = (
            max_pending if max_pending is not None else settings.playback_webhook_max_pending
        )
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._pending_count = 0
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, worker_count),
            thread_name_prefix="playback-thaw",
        )

    def enqueue(
        self, cold_paths: list[Path], worker: Callable[[Path], None]
    ) -> tuple[list[str], list[str], list[str]]:
        """
        Queue paths for background thaw.

        Returns (queued, duplicates, dropped_due_to_backpressure).
        """
        queued: list[str] = []
        duplicates: list[str] = []
        dropped: list[str] = []

        for cold_path in cold_paths:
            key = normalize_path_key(cold_path)
            with self._lock:
                if key in self._in_flight:
                    duplicates.append(str(cold_path))
                    continue
                if self._pending_count >= self._max_pending:
                    dropped.append(str(cold_path))
                    logger.warning(
                        "Playback thaw backpressure: dropping %s (pending=%s)",
                        cold_path,
                        self._pending_count,
                    )
                    continue
                self._in_flight.add(key)
                self._pending_count += 1
                queued.append(str(cold_path))

            self._executor.submit(self._run_worker, key, cold_path, worker)

        return queued, duplicates, dropped

    def _run_worker(self, key: str, cold_path: Path, worker: Callable[[Path], None]) -> None:
        try:
            worker(cold_path)
        except Exception:
            logger.exception("Playback thaw worker failed for %s", cold_path)
        finally:
            with self._lock:
                self._in_flight.discard(key)
                self._pending_count = max(0, self._pending_count - 1)


playback_thaw_queue = PlaybackThawQueue()
