from pathlib import Path

import pytest

from app.utils.cold_path_mapping import (
    hot_destination_is_safe,
    map_cold_file_to_hot_path,
    relative_path_under_root,
)


@pytest.mark.unit
def test_relative_path_rejects_symlink(tmp_path: Path):
    root = tmp_path / "cold"
    root.mkdir()
    real = root / "movie.mkv"
    real.write_text("x")
    link = root / "link.mkv"
    link.symlink_to(real)
    assert relative_path_under_root(link, root) is None


@pytest.mark.unit
def test_map_cold_to_hot_preserves_structure(tmp_path: Path):
    hot_root = tmp_path / "hot"
    cold_root = tmp_path / "cold"
    hot_root.mkdir()
    cold_root.mkdir()
    nested = cold_root / "a" / "b.mkv"
    nested.parent.mkdir()
    nested.write_text("data")

    mapped = map_cold_file_to_hot_path(nested, cold_root, hot_root)
    assert mapped == hot_root / "a" / "b.mkv"


@pytest.mark.unit
def test_hot_destination_rejects_existing_regular_file(tmp_path: Path):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    target = hot_root / "exists.mkv"
    target.write_text("already here")
    assert hot_destination_is_safe(target, hot_root) is False


@pytest.mark.unit
def test_hot_destination_allows_missing_or_symlink(tmp_path: Path):
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    missing = hot_root / "new.mkv"
    assert hot_destination_is_safe(missing, hot_root) is True

    real = hot_root / "real.mkv"
    real.write_text("x")
    symlink = hot_root / "sym.mkv"
    symlink.symlink_to(real)
    assert hot_destination_is_safe(symlink, hot_root) is True
