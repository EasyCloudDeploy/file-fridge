"""Tests for playback path utilities."""

from pathlib import Path

import pytest

from app.config import settings
from app.utils import playback_paths


@pytest.mark.unit
def test_translate_incoming_playback_path_rejects_media2_prefix(monkeypatch):
    monkeypatch.setattr(settings, "playback_webhook_incoming_path_prefix", "/media")
    monkeypatch.setattr(settings, "playback_webhook_local_path_prefix", "/mnt/media")
    assert playback_paths.translate_incoming_playback_path("/media2/show.mkv") == "/media2/show.mkv"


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
def test_episode_filename_matches_multi_episode_file():
    name = "Show.S01E01E02.mkv"
    assert playback_paths.episode_filename_matches_identity(name, 1, 1)
    assert playback_paths.episode_filename_matches_identity(name, 1, 2)
    assert not playback_paths.episode_filename_matches_identity(name, 1, 3)


@pytest.mark.unit
def test_episode_fallback_does_not_match_longer_episode_number():
    assert not playback_paths.episode_filename_matches_identity("Show.S01E010.mkv", 1, 1)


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


@pytest.mark.unit
def test_pre_thaw_does_not_queue_other_show_or_season(tmp_path):
    season_dir = tmp_path / "season"
    season_dir.mkdir()
    played = season_dir / "ShowA.S01E01.mkv"
    played.write_bytes(b"1")
    other_show = season_dir / "ShowB.S01E02.mkv"
    other_show.write_bytes(b"2")
    other_season = season_dir / "ShowA.S05E02.mkv"
    other_season.write_bytes(b"3")
    next_ep = season_dir / "ShowA.S01E02.mkv"
    next_ep.write_bytes(b"4")

    def is_hot(_: Path) -> bool:
        return False

    def is_cold(path: Path) -> bool:
        return path.exists()

    found = playback_paths.find_next_cold_episode_paths(
        played, 3, is_on_hot=is_hot, is_cold_regular_file=is_cold
    )
    assert found == [next_ep]
