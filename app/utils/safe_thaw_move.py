"""TOCTOU-safe moves for legacy cold-file thaws (no FileRecord)."""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path

from app.utils.noatime_io import open_readonly_noatime

logger = logging.getLogger(__name__)

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class SafeThawMoveError(Exception):
    """Raised when a thaw move is rejected for safety reasons."""


def is_regular_file_nofollow(path: Path) -> bool:
    """True when path is a regular file (not a symlink or special file)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def hot_destination_available_for_thaw(hot_path: Path) -> bool:
    """Destination may be missing or a symlink; reject regular files and directories."""
    try:
        st = os.lstat(hot_path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode)


def _open_directory_nofollow(path: Path) -> int:
    flags = os.O_RDONLY | _O_DIRECTORY
    if _O_NOFOLLOW:
        flags |= _O_NOFOLLOW
    return os.open(path, flags)


def ensure_destination_parents_under_root(hot_root: Path, dest_file: Path) -> int:
    """
    Ensure parent directories of dest_file exist under hot_root without following symlinks.

    Returns a file descriptor for the destination parent directory (caller must close).
    """
    root_resolved = hot_root.resolve()
    try:
        rel = dest_file.relative_to(hot_root)
    except ValueError as exc:
        raise SafeThawMoveError("Destination escapes monitored hot root") from exc
    if ".." in rel.parts:
        raise SafeThawMoveError("Destination escapes monitored hot root")

    dir_fd = _open_directory_nofollow(root_resolved)
    try:
        for part in rel.parent.parts:
            try:
                next_fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=dir_fd)
            except FileNotFoundError:
                os.mkdir(part, mode=0o755, dir_fd=dir_fd)
                next_fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=dir_fd)
            except OSError as exc:
                raise SafeThawMoveError(f"Unsafe parent component {part!r}: {exc}") from exc
            os.close(dir_fd)
            dir_fd = next_fd
        return dir_fd
    except Exception:
        os.close(dir_fd)
        raise


def _remove_symlink_at_destination(parent_fd: int, name: str) -> None:
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)


def _copy_regular_file_to_new_destination(
    source: Path,
    parent_fd: int,
    name: str,
    progress_callback: Callable[[int], None] | None,
) -> None:
    dest_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if _O_NOFOLLOW:
        dest_flags |= _O_NOFOLLOW
    dest_fd = os.open(name, dest_flags, mode=0o644, dir_fd=parent_fd)
    bytes_transferred = 0
    try:
        with open_readonly_noatime(source) as src:
            while True:
                chunk = src.read(64 * 1024)
                if not chunk:
                    break
                os.write(dest_fd, chunk)
                bytes_transferred += len(chunk)
                if progress_callback and bytes_transferred % (1024 * 1024) < len(chunk):
                    progress_callback(bytes_transferred)
        os.fsync(dest_fd)
        stat_info = os.lstat(source)
        os.utime(name, ns=(stat_info.st_atime_ns, stat_info.st_mtime_ns), dir_fd=parent_fd)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=parent_fd)
        raise
    finally:
        os.close(dest_fd)
    if progress_callback:
        progress_callback(bytes_transferred)


def _try_link_move(source: Path, dest: Path) -> bool:
    try:
        os.link(source, dest)
        os.unlink(source)
        return True
    except OSError as exc:
        if exc.errno in (errno.EXDEV, errno.EPERM):
            return False
        raise


def move_regular_file_to_hot_noclobber(
    source: Path,
    destination: Path,
    hot_root: Path,
    progress_callback: Callable[[int], None] | None = None,
) -> None:
    """
    Move a regular file from cold to hot without following symlinks or clobbering an
    existing regular-file destination.
    """
    if not is_regular_file_nofollow(source):
        raise SafeThawMoveError("Cold source is not a regular file")

    if not hot_destination_available_for_thaw(destination):
        raise SafeThawMoveError("Hot destination already occupied")

    parent_fd = ensure_destination_parents_under_root(hot_root, destination)
    dest_name = destination.name
    try:
        _remove_symlink_at_destination(parent_fd, dest_name)

        try:
            os.lstat(dest_name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise SafeThawMoveError(f"Cannot create destination: {exc}") from exc
        else:
            raise SafeThawMoveError("Hot destination already exists")

        if _try_link_move(source, destination):
            return

        _copy_regular_file_to_new_destination(source, parent_fd, dest_name, progress_callback)
        os.unlink(source)
    finally:
        os.close(parent_fd)
