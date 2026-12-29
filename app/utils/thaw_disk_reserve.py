"""Coordinated hot-disk space checks for concurrent scan thaws."""

from __future__ import annotations

import logging
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path

from app.config import settings
from app.utils.disk_validator import DiskSpaceValidator

logger = logging.getLogger(__name__)


@dataclass
class ThawBatchState:
    """Shared abort flag when a scan thaw batch runs out of hot disk space."""

    aborted: bool = False
    abort_reason: str | None = None
    skipped_after_abort: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def abort(self, reason: str) -> None:
        with self._lock:
            if not self.aborted:
                self.aborted = True
                self.abort_reason = reason

    def is_aborted(self) -> bool:
        with self._lock:
            return self.aborted

    def note_skipped(self) -> None:
        with self._lock:
            self.skipped_after_abort += 1


class InsufficientHotDiskSpaceError(ValueError):
    """Raised when hot storage cannot accept a thaw without breaching the safety reserve."""


class ThawHotDiskGuard:
    """
    Tracks in-flight thaw byte reservations per hot-storage root.

    Parallel thaw workers share one guard per scan batch so they do not collectively
    exceed available space before checksums or copies begin.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reserved_bytes: dict[str, int] = {}

    def reset(self) -> None:
        with self._lock:
            self._reserved_bytes.clear()

    @staticmethod
    def _required_bytes(file_size: int) -> int:
        return DiskSpaceValidator.required_bytes(file_size)

    def _safety_reserve_bytes(self) -> int:
        return max(0, int(settings.hot_thaw_disk_safety_reserve_bytes))

    def try_reserve(self, hot_root: Path, file_size: int) -> int:
        """
        Reserve space for one thaw if hot storage has enough free bytes.

        Returns the number of bytes reserved (for release). Raises
        InsufficientHotDiskSpaceError when the thaw must not proceed.
        """
        destination = hot_root if hot_root.is_dir() else hot_root.parent
        if not destination.exists():
            msg = f"Hot storage path does not exist: {destination}"
            raise ValueError(msg)

        required = self._required_bytes(file_size)
        root_key = str(destination.resolve())

        with self._lock:
            _total, _used, free = shutil.disk_usage(destination)
            safety = self._safety_reserve_bytes()
            already_reserved = self._reserved_bytes.get(root_key, 0)
            available = free - safety - already_reserved
            if available < required:
                free_mb = free / 1024 / 1024
                available_mb = max(0, available) / 1024 / 1024
                required_mb = required / 1024 / 1024
                msg = (
                    f"Insufficient hot disk space for thaw: {available_mb:.2f} MB available "
                    f"after reserve (free {free_mb:.2f} MB, safety reserve "
                    f"{safety / 1024 / 1024:.2f} MB, in-flight "
                    f"{already_reserved / 1024 / 1024:.2f} MB), "
                    f"{required_mb:.2f} MB required (including buffer)"
                )
                raise InsufficientHotDiskSpaceError(msg)

            self._reserved_bytes[root_key] = already_reserved + required
            return required

    def release(self, hot_root: Path, reserved_bytes: int) -> None:
        if reserved_bytes <= 0:
            return
        destination = hot_root if hot_root.is_dir() else hot_root.parent
        root_key = str(destination.resolve())
        with self._lock:
            current = self._reserved_bytes.get(root_key, 0)
            self._reserved_bytes[root_key] = max(0, current - reserved_bytes)
            if self._reserved_bytes[root_key] == 0:
                self._reserved_bytes.pop(root_key, None)


# Shared guard for automatic scan thaws (reset at the start of each thaw batch).
scan_thaw_disk_guard = ThawHotDiskGuard()
