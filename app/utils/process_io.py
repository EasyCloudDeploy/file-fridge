"""Detect whether other processes have a file open (Linux)."""

from __future__ import annotations

import logging
import os
import platform
from pathlib import Path

logger = logging.getLogger(__name__)


def is_file_open_by_other_process(file_path: Path) -> bool:
    """
    Return True if any process other than this one has an open fd to the file.

    On non-Linux platforms or when /proc cannot be read, returns False so moves
    are not blocked (fail-open for portability).
    """
    if platform.system() != "Linux":
        return False

    try:
        if not file_path.is_file():
            return False
        target = os.path.realpath(file_path)
    except OSError:
        return False

    current_pid = os.getpid()
    proc_root = Path("/proc")

    try:
        if not proc_root.is_dir():
            return False
    except OSError:
        return False

    try:
        for pid_entry in proc_root.iterdir():
            if not pid_entry.name.isdigit():
                continue
            pid = int(pid_entry.name)
            if pid == current_pid:
                continue
            fd_dir = pid_entry / "fd"
            try:
                for fd_link in fd_dir.iterdir():
                    try:
                        link_target = os.readlink(str(fd_link))
                    except OSError:
                        continue
                    if not link_target.startswith("/"):
                        continue
                    link_target = link_target.split(" (deleted)")[0]
                    try:
                        if os.path.realpath(link_target) == target:
                            logger.info(
                                "Skipping move: %s is open by pid %s",
                                file_path,
                                pid,
                            )
                            return True
                    except OSError:
                        continue
            except (OSError, PermissionError):
                continue
    except OSError as exc:
        logger.debug("Could not scan /proc for open files on %s: %s", file_path, exc)
        return False

    return False
