from pathlib import Path

import pytest

from app.utils.safe_thaw_move import SafeThawMoveError, move_regular_file_to_hot_noclobber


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
        move_regular_file_to_hot_noclobber(
            source=cold_root / cold_name,
            destination=hot_dest,
            hot_root=hot_root,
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
        move_regular_file_to_hot_noclobber(
            source=cold_file,
            destination=hot_dest,
            hot_root=hot_root,
        )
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
        move_regular_file_to_hot_noclobber(
            source=cold_file,
            destination=hot_dest,
            hot_root=hot_root,
        )
    assert hot_dest.read_text() == "keep-hot"
    assert cold_file.read_bytes() == b"cold-content"
