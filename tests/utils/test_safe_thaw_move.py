from pathlib import Path
from unittest.mock import patch

import os
import pytest

from app.utils.safe_thaw_move import SafeThawMoveError, move_regular_file_to_hot_noclobber


def _move(
    *,
    source: Path,
    destination: Path,
    hot_root: Path,
    cold_root: Path,
):
    return move_regular_file_to_hot_noclobber(
        source=source,
        destination=destination,
        hot_root=hot_root,
        cold_root=cold_root,
    )


@pytest.mark.unit
def test_rejects_cold_side_symlink_swap(tmp_path: Path):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    cold_root = tmp_path / "cold"
    cold_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_text("untouched")

    cold_name = "movie.mkv"
    real_cold = cold_root / cold_name
    real_cold.write_bytes(b"cold-bytes")
    real_cold.unlink()
    (cold_root / cold_name).symlink_to(victim)

    hot_dest = hot_root / cold_name
    with pytest.raises(SafeThawMoveError):
        _move(
            source=cold_root / cold_name,
            destination=hot_dest,
            hot_root=hot_root,
            cold_root=cold_root,
        )
    assert victim.read_text() == "untouched"
    assert victim.exists()
    assert not hot_dest.exists()


@pytest.mark.unit
def test_rejects_hot_parent_directory_symlink_escape(tmp_path: Path):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    outside = tmp_path / "outside_escape"
    outside.mkdir()
    cold_root = tmp_path / "cold"
    cold_root.mkdir()

    movies = hot_root / "movies"
    movies.mkdir()
    movies.rmdir()
    movies.symlink_to(outside)

    cold_file = cold_root / "movies" / "title.mkv"
    cold_file.parent.mkdir(parents=True)
    cold_file.write_bytes(b"data")
    hot_dest = hot_root / "movies" / "title.mkv"

    with pytest.raises(SafeThawMoveError):
        _move(source=cold_file, destination=hot_dest, hot_root=hot_root, cold_root=cold_root)
    assert cold_file.exists()
    assert list(outside.iterdir()) == []
    assert not hot_dest.exists()


@pytest.mark.unit
def test_rejects_existing_hot_regular_file_without_clobber(tmp_path: Path):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    cold_root = tmp_path / "cold"
    cold_root.mkdir()

    cold_file = cold_root / "show.mkv"
    cold_file.write_bytes(b"cold-content")
    hot_dest = hot_root / "show.mkv"
    hot_dest.write_text("keep-hot")

    with pytest.raises(SafeThawMoveError):
        _move(source=cold_file, destination=hot_dest, hot_root=hot_root, cold_root=cold_root)
    assert hot_dest.read_text() == "keep-hot"
    assert cold_file.read_bytes() == b"cold-content"


@pytest.mark.unit
def test_same_filesystem_link_uses_dir_fds(tmp_path: Path, monkeypatch):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    cold_root = tmp_path / "cold"
    cold_root.mkdir()
    cold_file = cold_root / "clip.mkv"
    cold_file.write_bytes(b"link-me")
    hot_dest = hot_root / "clip.mkv"

    captured: dict = {}

    real_link = os.link

    def recording_link(src, dst, **kwargs):
        captured.update(kwargs)
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", recording_link)

    _move(source=cold_file, destination=hot_dest, hot_root=hot_root, cold_root=cold_root)

    assert captured.get("follow_symlinks") is False
    assert "src_dir_fd" in captured and "dst_dir_fd" in captured
    assert isinstance(captured["src_dir_fd"], int)
    assert isinstance(captured["dst_dir_fd"], int)
    assert hot_dest.read_bytes() == b"link-me"
    assert not cold_file.exists()


@pytest.mark.unit
def test_cross_filesystem_copy_uses_nofollow_fd_and_preserves_mode(tmp_path: Path, monkeypatch):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    cold_root = tmp_path / "cold"
    cold_root.mkdir()
    cold_file = cold_root / "big.mkv"
    cold_file.write_bytes(b"copy-bytes")
    cold_file.chmod(0o600)
    hot_dest = hot_root / "big.mkv"

    monkeypatch.setattr(
        "app.utils.safe_thaw_move._try_link_move",
        lambda *_a, **_k: False,
    )

    import app.utils.safe_thaw_move as stm

    fd_open_calls: list[tuple[int, str]] = []
    real_open_cold = stm._open_cold_source_fd

    def spy_open_cold(src_parent_fd: int, source_name: str):
        fd_open_calls.append((src_parent_fd, source_name))
        return real_open_cold(src_parent_fd, source_name)

    monkeypatch.setattr(stm, "_open_cold_source_fd", spy_open_cold)

    _move(source=cold_file, destination=hot_dest, hot_root=hot_root, cold_root=cold_root)

    assert len(fd_open_calls) == 1
    assert fd_open_calls[0][1] == cold_file.name
    assert hot_dest.read_bytes() == b"copy-bytes"
    assert not cold_file.exists()
    assert (hot_dest.stat().st_mode & 0o777) == 0o600
