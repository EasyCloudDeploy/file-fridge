"""TOCTOU-safe moves for legacy cold-file thaws (no FileRecord)."""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import platform
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

logger = logging.getLogger(__name__)

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NOATIME = getattr(os, "O_NOATIME", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

VerifyDestination = Callable[[Path], None]


class SafeThawMoveError(Exception):
    """Raised when a thaw move is rejected for safety reasons."""


class SafeThawChecksumError(SafeThawMoveError):
    """Hot copy failed verification; cold source was left intact."""


@contextlib.contextmanager
def _held_dir_fd(fd: int) -> Iterator[int]:
    try:
        yield fd
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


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


def ensure_source_parent_under_root(cold_root: Path, source_file: Path) -> tuple[int, str]:
    """
    Open the cold source parent directory under cold_root without following symlinks.

    Returns (parent_dir_fd, source_basename). Caller must close parent_dir_fd.
    """
    root_resolved = cold_root.resolve()
    try:
        rel = source_file.relative_to(cold_root)
    except ValueError as exc:
        msg = "Source escapes monitored cold root"
        raise SafeThawMoveError(msg) from exc
    if ".." in rel.parts:
        msg = "Source escapes monitored cold root"
        raise SafeThawMoveError(msg)

    source_name = rel.name
    dir_fd = _open_directory_nofollow(root_resolved)
    try:
        for part in rel.parent.parts:
            try:
                next_fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=dir_fd)
            except OSError as exc:
                msg = f"Unsafe cold parent component {part!r}: {exc}"
                raise SafeThawMoveError(msg) from exc
            os.close(dir_fd)
            dir_fd = next_fd
        return dir_fd, source_name
    except Exception:
        os.close(dir_fd)
        raise


def ensure_destination_parents_under_root(hot_root: Path, dest_file: Path) -> int:
    """
    Ensure parent directories of dest_file exist under hot_root without following symlinks.

    Returns a file descriptor for the destination parent directory (caller must close).
    """
    root_resolved = hot_root.resolve()
    try:
        rel = dest_file.relative_to(hot_root)
    except ValueError as exc:
        msg = "Destination escapes monitored hot root"
        raise SafeThawMoveError(msg) from exc
    if ".." in rel.parts:
        msg = "Destination escapes monitored hot root"
        raise SafeThawMoveError(msg)

    dir_fd = _open_directory_nofollow(root_resolved)
    try:
        for part in rel.parent.parts:
            try:
                next_fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=dir_fd)
            except FileNotFoundError:
                os.mkdir(part, mode=0o755, dir_fd=dir_fd)
                next_fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=dir_fd)
            except OSError as exc:
                msg = f"Unsafe parent component {part!r}: {exc}"
                raise SafeThawMoveError(msg) from exc
            os.close(dir_fd)
            dir_fd = next_fd
        return dir_fd
    except Exception:
        os.close(dir_fd)
        raise


def _require_regular_file(dir_fd: int, name: str) -> os.stat_result:
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except OSError as exc:
        msg = f"Cannot stat cold source: {exc}"
        raise SafeThawMoveError(msg) from exc
    if not stat.S_ISREG(st.st_mode):
        msg = "Cold source is not a regular file"
        raise SafeThawMoveError(msg)
    return st


def _remove_symlink_at_destination(parent_fd: int, name: str) -> None:
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)


def _open_cold_source_fd(src_parent_fd: int, source_name: str) -> tuple[int, os.stat_result]:
    """Open the cold file relative to its pinned parent without following symlinks."""
    noatime = platform.system() == "Linux" and _O_NOATIME
    flag_sets: list[int] = []
    base = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK
    if noatime:
        flag_sets.append(base | _O_NOATIME)
    flag_sets.append(base)

    last_exc: OSError | None = None
    for flags in flag_sets:
        try:
            fd = os.open(source_name, flags, dir_fd=src_parent_fd)
            try:
                st = os.fstat(fd)
            except OSError as exc:
                os.close(fd)
                raise SafeThawMoveError(f"Cannot stat opened source: {exc}") from exc
            if not stat.S_ISREG(st.st_mode):
                os.close(fd)
                msg = "Cold source is not a regular file"
                raise SafeThawMoveError(msg)
            return fd, st
        except OSError as exc:
            last_exc = exc
            if flags & _O_NOATIME and exc.errno in (errno.EPERM, errno.EINVAL, errno.ENOSYS):
                continue
            msg = f"Cannot open cold source safely: {exc}"
            raise SafeThawMoveError(msg) from exc

    assert last_exc is not None
    msg = f"Cannot open cold source safely: {last_exc}"
    raise SafeThawMoveError(msg) from last_exc


def _rollback_hot_destination(dst_parent_fd: int, dest_name: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(dest_name, dir_fd=dst_parent_fd)


def _verify_then_unlink_cold(
    destination: Path,
    verify_destination: VerifyDestination | None,
    dst_parent_fd: int,
    dest_name: str,
    src_parent_fd: int,
    source_name: str,
) -> None:
    try:
        if verify_destination is not None:
            verify_destination(destination)
        os.unlink(source_name, dir_fd=src_parent_fd)
    except Exception:
        _rollback_hot_destination(dst_parent_fd, dest_name)
        raise


def _copy_regular_file_to_new_destination(
    src_parent_fd: int,
    source_name: str,
    dst_parent_fd: int,
    dest_name: str,
    destination: Path,
    progress_callback: Callable[[int], None] | None,
    verify_destination: VerifyDestination | None,
) -> None:
    src_fd, src_st = _open_cold_source_fd(src_parent_fd, source_name)
    bytes_transferred = 0
    try:
        dest_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if _O_NOFOLLOW:
            dest_flags |= _O_NOFOLLOW
        dest_mode = stat.S_IMODE(src_st.st_mode)
        dest_fd = os.open(dest_name, dest_flags, mode=dest_mode, dir_fd=dst_parent_fd)
        try:
            while True:
                chunk = os.read(src_fd, 64 * 1024)
                if not chunk:
                    break
                os.write(dest_fd, chunk)
                bytes_transferred += len(chunk)
                if progress_callback and bytes_transferred % (1024 * 1024) < len(chunk):
                    progress_callback(bytes_transferred)
            os.fsync(dest_fd)
            os.utime(
                dest_name,
                ns=(src_st.st_atime_ns, src_st.st_mtime_ns),
                dir_fd=dst_parent_fd,
            )
        except Exception:
            _rollback_hot_destination(dst_parent_fd, dest_name)
            raise
        finally:
            os.close(dest_fd)
    finally:
        os.close(src_fd)

    if progress_callback:
        progress_callback(bytes_transferred)

    _verify_then_unlink_cold(
        destination,
        verify_destination,
        dst_parent_fd,
        dest_name,
        src_parent_fd,
        source_name,
    )


def _try_link_move(
    src_parent_fd: int,
    source_name: str,
    dst_parent_fd: int,
    dest_name: str,
    destination: Path,
    verify_destination: VerifyDestination | None,
) -> bool:
    try:
        os.link(
            source_name,
            dest_name,
            src_dir_fd=src_parent_fd,
            dst_dir_fd=dst_parent_fd,
            follow_symlinks=False,
        )
    except OSError as exc:
        if exc.errno in (errno.EXDEV, errno.EPERM):
            return False
        raise

    try:
        _verify_then_unlink_cold(
            destination,
            verify_destination,
            dst_parent_fd,
            dest_name,
            src_parent_fd,
            source_name,
        )
    except Exception:
        raise
    return True


def validate_hot_parent_chain(hot_root: Path, dest_file: Path) -> None:
    """Ensure parent directories of dest_file exist safely under hot_root (no symlink escapes)."""
    parent_fd = ensure_destination_parents_under_root(hot_root, dest_file)
    os.close(parent_fd)


def safe_unlink_cold_regular_file(cold_root: Path, source_file: Path) -> None:
    """Unlink a cold regular file without following symlinked parents under cold_root."""
    parent_fd, name = ensure_source_parent_under_root(cold_root, source_file)
    with _held_dir_fd(parent_fd):
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            msg = "Cold file is not a regular file"
            raise SafeThawMoveError(msg)
        os.unlink(name, dir_fd=parent_fd)


def safe_remove_hot_symlink_target(hot_root: Path, hot_path: Path) -> None:
    """
    Remove a symlink at hot_path when its parent chain is pinned under hot_root.

    Rejects non-symlink entries at the hot path (caller must use safe move for those).
    """
    parent_fd = ensure_destination_parents_under_root(hot_root, hot_path)
    with _held_dir_fd(parent_fd):
        name = hot_path.name
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            os.unlink(name, dir_fd=parent_fd)
            return
        if stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode):
            msg = "Hot path is not a symlink"
            raise SafeThawMoveError(msg)
        msg = "Unsafe hot path type for symlink thaw"
        raise SafeThawMoveError(msg)


def move_regular_file_to_hot_noclobber(
    source: Path,
    destination: Path,
    hot_root: Path,
    cold_root: Path,
    progress_callback: Callable[[int], None] | None = None,
    verify_destination: VerifyDestination | None = None,
) -> None:
    """
    Move a regular file from cold to hot without following symlinks or clobbering an
    existing regular-file destination.

    When verify_destination is set, it runs after the hot file is created and before
    the cold source is unlinked. On failure the hot copy is removed and the cold file
    remains intact.
    """
    if not is_regular_file_nofollow(source):
        msg = "Cold source is not a regular file"
        raise SafeThawMoveError(msg)

    if not hot_destination_available_for_thaw(destination):
        msg = "Hot destination already occupied"
        raise SafeThawMoveError(msg)

    src_parent_fd, source_name = ensure_source_parent_under_root(cold_root, source)
    with _held_dir_fd(src_parent_fd):
        dst_parent_fd = ensure_destination_parents_under_root(hot_root, destination)
        with _held_dir_fd(dst_parent_fd):
            dest_name = destination.name
            _require_regular_file(src_parent_fd, source_name)
            _remove_symlink_at_destination(dst_parent_fd, dest_name)

            try:
                os.lstat(dest_name, dir_fd=dst_parent_fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                msg = f"Cannot create destination: {exc}"
                raise SafeThawMoveError(msg) from exc
            else:
                msg = "Hot destination already exists"
                raise SafeThawMoveError(msg)

            if _try_link_move(
                src_parent_fd,
                source_name,
                dst_parent_fd,
                dest_name,
                destination,
                verify_destination,
            ):
                return

            _copy_regular_file_to_new_destination(
                src_parent_fd,
                source_name,
                dst_parent_fd,
                dest_name,
                destination,
                progress_callback,
                verify_destination,
            )
