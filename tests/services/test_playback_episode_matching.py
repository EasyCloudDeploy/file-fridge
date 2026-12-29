"""Episode identity matching for playback webhook metadata resolution."""

from datetime import UTC, datetime

from app.models import FileInventory, StorageType
from app.services.playback_webhook_parser import ParsedPlaybackEvent, PlaybackSource
from app.services.playback_webhook_service import PlaybackWebhookService


def test_episode_metadata_does_not_match_other_episodes(db_session, tmp_path):
    hot = tmp_path / "hot"
    hot.mkdir()
    show_dir = hot / "Show"
    show_dir.mkdir()

    e1 = show_dir / "Show.S01E01.mkv"
    e2 = show_dir / "Show.S01E02.mkv"
    e1.write_bytes(b"1")
    e2.write_bytes(b"2")

    for fp in (e1, e2):
        db_session.add(
            FileInventory(
                path_id=1,
                file_path=str(fp),
                storage_type=StorageType.HOT,
                file_size=1,
                file_mtime=datetime.now(tz=UTC),
            )
        )
    db_session.commit()

    service = PlaybackWebhookService()
    event = ParsedPlaybackEvent(
        source=PlaybackSource.TAUTULLI,
        raw_event="play",
        should_thaw=False,
        file_path=None,
        media_type="episode",
        title=None,
        show_title="Show",
        season_num=1,
        episode_num=1,
    )
    _, playback_paths = service._resolve_episode_metadata(db_session, event)
    assert str(e1) in playback_paths
    assert str(e2) not in playback_paths
