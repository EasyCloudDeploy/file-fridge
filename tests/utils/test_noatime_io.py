import errno
import os
import platform
from pathlib import Path
from unittest.mock import patch

import pytest

from app.utils import noatime_io


@pytest.mark.unit
class TestNoatimeIo:
    def test_fallback_when_eperm(self, tmp_path: Path):
        target = tmp_path / "data.bin"
        target.write_bytes(b"abc")
        noatime_flag = 0o1000000

        def fake_open(path, flags, follow_symlinks=True):  # noqa: ARG001
            if flags & noatime_flag:
                raise OSError(errno.EPERM, "Operation not permitted")
            return os.open(path, os.O_RDONLY)

        with (
            patch.object(platform, "system", return_value="Linux"),
            patch("app.utils.noatime_io._O_NOATIME", noatime_flag),
            patch("app.utils.noatime_io.os.open", side_effect=fake_open),
        ):
            with noatime_io.open_readonly_noatime(target) as handle:
                assert handle.read() == b"abc"

    def test_uses_noatime_on_linux(self, tmp_path: Path):
        target = tmp_path / "data.bin"
        target.write_bytes(b"xyz")
        noatime_flag = getattr(os, "O_NOATIME", 0o1000000) or 0o1000000

        with (
            patch.object(platform, "system", return_value="Linux"),
            patch("app.utils.noatime_io._O_NOATIME", noatime_flag),
            patch("app.utils.noatime_io.os.open", wraps=os.open) as mock_open,
        ):
            with noatime_io.open_readonly_noatime(target) as handle:
                assert handle.read() == b"xyz"
        assert mock_open.call_args[0][1] & noatime_flag
