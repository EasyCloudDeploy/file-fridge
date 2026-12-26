"""Tests for playback webhook payload parsing."""

import pytest

from app.services.playback_webhook_parser import (
    detect_and_parse_json,
    parse_plex_payload,
    parse_tautulli_payload,
)


@pytest.mark.unit
def test_parse_tautulli_play_action():
    event = parse_tautulli_payload(
        {"action": "play", "file": "/mnt/cold/movie.mkv", "media_type": "movie"}
    )
    assert event.should_thaw is True
    assert event.file_path == "/mnt/cold/movie.mkv"


@pytest.mark.unit
def test_parse_tautulli_pause_ignored():
    event = parse_tautulli_payload({"action": "pause", "file": "/mnt/cold/movie.mkv"})
    assert event.should_thaw is False


@pytest.mark.unit
def test_parse_plex_media_play():
    event = parse_plex_payload(
        {
            "event": "media.play",
            "Metadata": {
                "type": "episode",
                "grandparentTitle": "Show",
                "parentIndex": 1,
                "index": 2,
            },
        }
    )
    assert event.should_thaw is True
    assert event.season_num == 1
    assert event.episode_num == 2


@pytest.mark.unit
def test_detect_json_prefers_tautulli_shape():
    event = detect_and_parse_json({"action": "play", "filepath": "/a/b.mkv"})
    assert event.file_path == "/a/b.mkv"
