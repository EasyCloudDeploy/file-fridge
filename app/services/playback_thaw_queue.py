"""Deduplicated background execution for playback-triggered thaws."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from app.utils.playback_paths import normalize_path_key

logger = logging.getLogger(__name__)


class PlaybackThawQueue:
    """Ensures only one in-flight thaw per cold path key."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()

    def enqueue(
        self, cold_paths: list[Path], worker: Callable[[Path], None]
    ) -> tuple[list[str], list[str]]:
        """
        Queue paths for background thaw.

        Returns (queued_keys, duplicate_keys) as string paths for API responses.
        """
        queued: list[str] = []
        duplicates: list[str] = []

        for cold_path in cold_paths:
            key = normalize_path_key(cold_path)
            with self._lock:
                if key in self._in_flight:
                    duplicates.append(str(cold_path))
                    continue
                self._in_flight.add(key)
                queued.append(str(cold_path))

            thread = threading.Thread(
                target=self._run_worker,
                args=(key, cold_path, worker),
                name=f"playback-thaw-{cold_path.name}",
                daemon=True,
            )
            thread.start()

        return queued, duplicates

    def _run_worker(self, key: str, cold_path: Path, worker: Callable[[Path], None]) -> None:
        try:
            worker(cold_path)
        except Exception:
            logger.exception("Playback thaw worker failed for %s", cold_path)
        finally:
            with self._lock:
                self._in_flight.discard(key)


playback_thaw_queue = PlaybackThawQueue()
