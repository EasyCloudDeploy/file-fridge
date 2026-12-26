from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.utils import process_io


@pytest.mark.unit
def test_detects_open_file_when_proc_lists_other_pid(tmp_path: Path, monkeypatch):
    target = tmp_path / "stream.mkv"
    target.write_text("content")
    resolved = str(target.resolve())

    fake_pid = MagicMock()
    fake_pid.name = "4242"
    fake_fd = MagicMock()
    fake_fd_link = MagicMock()

    fake_proc = MagicMock()
    fake_proc.is_dir.return_value = True
    fake_proc.iterdir.return_value = [fake_pid]
    fake_pid.__truediv__ = lambda _self, other: fake_fd if other == "fd" else MagicMock()
    fake_fd.iterdir.return_value = [fake_fd_link]

    real_path = Path

    def path_factory(arg):
        if arg == "/proc":
            return fake_proc
        return real_path(arg)

    monkeypatch.setattr(process_io.os, "getpid", lambda: 1)
    with (
        patch("app.utils.process_io.platform.system", return_value="Linux"),
        patch("app.utils.process_io.os.path.realpath", side_effect=lambda p: resolved),
        patch("app.utils.process_io.os.readlink", return_value=resolved),
        patch("app.utils.process_io.Path", side_effect=path_factory),
    ):
        assert process_io.is_file_open_by_other_process(target) is True


@pytest.mark.unit
def test_non_linux_always_false(tmp_path: Path):
    target = tmp_path / "f.txt"
    target.write_text("x")
    with patch("app.utils.process_io.platform.system", return_value="Darwin"):
        assert process_io.is_file_open_by_other_process(target) is False