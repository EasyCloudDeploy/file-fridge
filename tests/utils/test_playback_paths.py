"""Tests for playback path utilities."""

from pathlib import Path

import pytest

from app.config import settings
from app.utils import playback_paths


@pytest.mark.unit
def test_translate_incoming_playback_path(monkeypatch):
    monkeypatch.setattr(settings, "playback_webhook_incoming_path_prefix", "/container/media")
    monkeypatch.setattr(settings, "playback_webhook_local_path_prefix", "/mnt/media")
    assert (
        playback_paths.translate_incoming_playback_path("/container/media/tv/Show/S01E01.mkv")
        == "/mnt/media/tv/Show/S01E01.mkv"
    )


@pytest.mark.unit
def test_parse_episode_from_filename():
    identity = playback_paths.parse_episode_from_filename("Show.Name.S01E03.1080p.mkv")
    assert identity is not None
    assert identity.season == 1
    assert identity.episode == 3


@pytest.mark.unit
def test_find_next_cold_episode_paths(tmp_path):
    season_dir = tmp_path / "season"
    season_dir.mkdir()
    played = season_dir / "Show.S01E03.mkv"
    played.write_bytes(b"3")
    nxt = season_dir / "Show.S01E04.mkv"
    nxt.write_bytes(b"4")
    outside = tmp_path / "Show.S01E05.mkv"
    outside.write_bytes(b"5")

    def is_hot(_: Path) -> bool:
        return False

    def is_cold(path: Path) -> bool:
        return path.exists() and path.parent == season_dir

    found = playback_paths.find_next_cold_episode_paths(
        played, 2, is_on_hot=is_hot, is_cold_regular_file=is_cold
    )
    assert found == [nxt]
