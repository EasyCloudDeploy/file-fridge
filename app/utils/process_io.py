"""Detect whether other processes have a file open (Linux)."""

from __future__ import annotations

import logging
import os
import platform
from pathlib import Path

logger = logging.getLogger(__name__)


def _normalized_realpath(file_path: Path) -> str | None:
    try:
        if not file_path.is_file():
            return None
        return os.path.realpath(file_path)
    except OSError:
        return None


def _fd_points_at_target(fd_link: Path, target: str) -> bool:
    try:
        link_target = os.readlink(str(fd_link))
    except OSError:
        return False
    if not link_target.startswith("/"):
        return False
    link_target = link_target.split(" (deleted)")[0]
    try:
        return os.path.realpath(link_target) == target
    except OSError:
        return False


def _pid_has_file_open(pid_entry: Path, current_pid: int, target: str) -> bool:
    if not pid_entry.name.isdigit():
        return False
    pid = int(pid_entry.name)
    if pid == current_pid:
        return False
    fd_dir = pid_entry / "fd"
    try:
        for fd_link in fd_dir.iterdir():
            if _fd_points_at_target(fd_link, target):
                return True
    except OSError:
        return False
    return False


def is_file_open_by_other_process(file_path: Path) -> bool:
    """
    Return True if any process other than this one has an open fd to the file.

    On non-Linux platforms or when /proc cannot be read, returns False so moves
    are not blocked (fail-open for portability).
    """
    if platform.system() != "Linux":
        return False

    target = _normalized_realpath(file_path)
    if target is None:
        return False

    proc_root = Path("/proc")
    try:
        if not proc_root.is_dir():
            return False
    except OSError:
        return False

    current_pid = os.getpid()
    try:
        for pid_entry in proc_root.iterdir():
            if _pid_has_file_open(pid_entry, current_pid, target):
                logger.info(
                    "Skipping move: %s is open by pid %s",
                    file_path,
                    pid_entry.name,
                )
                return True
    except OSError as exc:
        logger.debug("Could not scan /proc for open files on %s: %s", file_path, exc)
        return False

    return False
