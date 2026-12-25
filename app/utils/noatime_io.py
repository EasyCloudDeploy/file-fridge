"""Read-only file opens that avoid updating atime on Linux."""

from __future__ import annotations

import errno
import os
import platform
from pathlib import Path
from typing import IO, Union

PathLike = Union[str, Path]

# Available on Linux; absent on macOS/Windows.
_O_NOATIME = getattr(os, "O_NOATIME", 0)


def open_readonly_noatime(path: PathLike, buffering: int = -1) -> IO[bytes]:
    """
    Open a file read-only without updating atime when the OS supports it.

    On Linux, uses O_NOATIME. Falls back to a normal read if O_NOATIME is
    unsupported or raises EPERM (e.g. non-owner files).
    """
    file_path = Path(path)
    if platform.system() == "Linux" and _O_NOATIME:
        try:
            flags = os.O_RDONLY | _O_NOATIME
            try:
                fd = os.open(file_path, flags, follow_symlinks=True)
            except TypeError:
                fd = os.open(file_path, flags)
            try:
                return os.fdopen(fd, "rb", buffering=buffering)
            except Exception:
                os.close(fd)
                raise
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EINVAL, errno.ENOSYS):
                return file_path.open("rb", buffering=buffering)
            raise
    return file_path.open("rb", buffering=buffering)
