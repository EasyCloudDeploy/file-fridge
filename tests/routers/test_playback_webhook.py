"""Tests for Plex/Tautulli playback webhook endpoints."""

import json
import threading
import time
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.models import (
    ColdStorageLocation,
    FileInventory,
    FileStatus,
    MonitoredPath,
    StorageType,
    User,
)
from app.security import create_access_token
from app.services.playback_thaw_queue import playback_thaw_queue


@pytest.fixture
def webhook_token(monkeypatch):
    token = "test-playback-webhook-secret"
    monkeypatch.setattr(settings, "playback_webhook_token", token)
    return token


@pytest.fixture
def plex_paths(db_session, tmp_path):
    hot_dir = tmp_path / "hot"
    cold_dir = tmp_path / "cold"
    hot_dir.mkdir()
    cold_dir.mkdir()

    cold_loc = ColdStorageLocation(name="Cold", path=str(cold_dir))
    db_session.add(cold_loc)
    db_session.flush()

    monitored = MonitoredPath(
        name="Media",
        source_path=str(hot_dir),
        operation_type="move",
        enabled=True,
    )
    monitored.storage_locations.append(cold_loc)
    db_session.add(monitored)
    db_session.commit()
    return hot_dir, cold_dir, monitored


def _tautulli_body(file_path: str, action: str = "play") -> dict:
    return {
        "action": action,
        "file": file_path,
        "media_type": "movie",
        "title": "Test Movie",
    }


@pytest.mark.unit
def test_playback_webhook_requires_auth(client: TestClient, plex_paths):
    _, cold_dir, _ = plex_paths
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"cold")

    response = client.post(
        "/api/v1/webhooks/playback",
        json=_tautulli_body(str(cold_file)),
    )
    assert response.status_code == 401
    assert "token" not in response.text.lower()


@pytest.mark.unit
def test_playback_webhook_rejects_invalid_token(client: TestClient, webhook_token, plex_paths):
    _, cold_dir, _ = plex_paths
    response = client.post(
        "/api/v1/webhooks/playback?token=wrong-secret",
        json=_tautulli_body(str(cold_dir / "movie.mkv")),
    )
    assert response.status_code == 401
    assert webhook_token not in response.text


@pytest.mark.unit
def test_playback_webhook_accepts_query_token(client: TestClient, webhook_token, plex_paths):
    _, cold_dir, _ = plex_paths
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"cold-data")

    with patch.object(
        playback_thaw_queue,
        "enqueue",
        return_value=([str(cold_file)], [], []),
    ) as mock_enqueue:
        response = client.post(
            f"/api/v1/webhooks/playback?token={webhook_token}",
            json=_tautulli_body(str(cold_file)),
        )
    assert response.status_code == 202
    assert response.json()["queued"]
    mock_enqueue.assert_called_once()


@pytest.mark.unit
def test_playback_webhook_accepts_bearer_jwt(
    client: TestClient, db_session, webhook_token, plex_paths
):
    _, cold_dir, _ = plex_paths
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"x")

    token = create_access_token(data={"sub": "apiuser", "roles": ["admin"]})
    db_session.add(
        User(
            username="apiuser",
            password_hash="x",
            roles=["admin"],
            is_active=True,
        )
    )
    db_session.commit()

    with patch.object(playback_thaw_queue, "enqueue", return_value=([str(cold_file)], [], [])):
        response = client.post(
            "/api/v1/webhooks/playback",
            json=_tautulli_body(str(cold_file)),
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 202


@pytest.mark.unit
def test_playback_webhook_ignores_pause(client: TestClient, webhook_token, plex_paths):
    _, cold_dir, _ = plex_paths
    response = client.post(
        f"/api/v1/webhooks/playback?token={webhook_token}",
        json=_tautulli_body(str(cold_dir / "movie.mkv"), action="pause"),
    )
    assert response.status_code == 202
    body = response.json()
    assert body["ignored"] is True
    assert body["queued"] == []


@pytest.mark.unit
def test_plex_multipart_payload(client: TestClient, webhook_token, plex_paths):
    _, cold_dir, _ = plex_paths
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"1")
    payload = json.dumps(
        {
            "event": "media.play",
            "Metadata": {"type": "movie", "title": "Movie", "file": str(cold_file)},
        }
    )
    with patch.object(playback_thaw_queue, "enqueue", return_value=([str(cold_file)], [], [])):
        response = client.post(
            f"/api/v1/webhooks/plex?token={webhook_token}",
            files={"payload": (None, payload)},
        )
    assert response.status_code == 202


@pytest.mark.unit
def test_path_prefix_translation(client: TestClient, webhook_token, plex_paths, monkeypatch):
    hot_dir, cold_dir, _ = plex_paths
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"a")
    monkeypatch.setattr(settings, "playback_webhook_incoming_path_prefix", "/plex/mnt")
    monkeypatch.setattr(settings, "playback_webhook_local_path_prefix", str(cold_dir.parent))

    incoming = f"/plex/mnt/cold/{cold_file.name}"
    with patch.object(playback_thaw_queue, "enqueue", return_value=([str(cold_file)], [], [])):
        response = client.post(
            f"/api/v1/webhooks/tautulli?token={webhook_token}",
            json=_tautulli_body(incoming),
        )
    assert response.status_code == 202


@pytest.mark.unit
def test_path_outside_cold_storage_skipped(client: TestClient, webhook_token, plex_paths):
    _, cold_dir, _ = plex_paths
    outside = cold_dir.parent / "outside.mkv"
    outside.write_bytes(b"x")
    response = client.post(
        f"/api/v1/webhooks/playback?token={webhook_token}",
        json=_tautulli_body(str(outside)),
    )
    assert response.status_code == 202
    assert response.json()["skipped"]


@pytest.mark.unit
def test_playback_updates_last_played_when_already_hot(
    client: TestClient, webhook_token, plex_paths, db_session
):
    hot_dir, cold_dir, monitored = plex_paths
    hot_file = hot_dir / "movie.mkv"
    hot_file.write_bytes(b"already-here")

    now = datetime.now(UTC)
    inv = FileInventory(
        path_id=monitored.id,
        file_path=str(hot_file),
        storage_type=StorageType.HOT,
        status=FileStatus.ACTIVE,
        file_size=hot_file.stat().st_size,
        file_mtime=now,
        last_seen=now,
        last_played_at=None,
    )
    db_session.add(inv)
    db_session.commit()
    inv_id = inv.id

    response = client.post(
        f"/api/v1/webhooks/playback?token={webhook_token}",
        json=_tautulli_body(str(hot_file)),
    )
    assert response.status_code in (200, 202)
    updated = db_session.query(FileInventory).filter(FileInventory.id == inv_id).one()
    assert updated.last_played_at is not None
    played_at = updated.last_played_at
    if played_at.tzinfo is None:
        played_at = played_at.replace(tzinfo=UTC)
    assert (datetime.now(UTC) - played_at).total_seconds() < 30


@pytest.mark.integration
def test_playback_thaw_moves_cold_file_to_hot(
    client: TestClient, webhook_token, plex_paths, db_session
):
    hot_dir, cold_dir, monitored = plex_paths
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"play-me")
    hot_target = hot_dir / "movie.mkv"

    now = datetime.now(UTC)
    db_session.add(
        FileInventory(
            path_id=monitored.id,
            file_path=str(cold_file),
            storage_type=StorageType.COLD,
            status=FileStatus.ACTIVE,
            file_size=cold_file.stat().st_size,
            file_mtime=now,
            last_seen=now,
        )
    )
    db_session.commit()

    def sync_enqueue(paths, worker):
        for path in paths:
            worker(path)
        return ([str(path) for path in paths], [], [])

    original_close = db_session.close
    db_session.close = lambda: None
    try:
        with (
            patch.object(playback_thaw_queue, "enqueue", side_effect=sync_enqueue),
            patch(
                "app.services.playback_webhook_service.SessionLocal",
                side_effect=lambda: db_session,
            ),
            patch(
                "app.services.file_workflow_service.SessionFactory",
                side_effect=lambda: db_session,
            ),
            patch("app.services.file_workflow_service.scan_progress_manager") as mock_progress,
        ):
            mock_progress.start_file_operation.return_value = "op"
            response = client.post(
                f"/api/v1/webhooks/playback?token={webhook_token}",
                json=_tautulli_body(str(cold_file)),
            )
        assert response.status_code == 202
        assert hot_target.is_file()
        assert not cold_file.exists()
        refreshed = (
            db_session.query(FileInventory)
            .filter(FileInventory.file_path == str(hot_target))
            .first()
        )
        assert refreshed is not None
        assert refreshed.last_played_at is not None
    finally:
        db_session.close = original_close


@pytest.mark.unit
def test_deduplicate_concurrent_webhook(client: TestClient, webhook_token, plex_paths):
    _, cold_dir, _ = plex_paths
    cold_file = cold_dir / "movie.mkv"
    cold_file.write_bytes(b"1")
    barrier = threading.Barrier(2)

    def slow_worker(_path):
        barrier.wait(timeout=2)
        time.sleep(0.2)

    with patch(
        "app.services.playback_webhook_service.playback_webhook_service._thaw_cold_path",
        side_effect=slow_worker,
    ):
        results: list[dict] = []

        def post_once():
            resp = client.post(
                f"/api/v1/webhooks/playback?token={webhook_token}",
                json=_tautulli_body(str(cold_file)),
            )
            results.append(resp.json())

        t1 = threading.Thread(target=post_once)
        t2 = threading.Thread(target=post_once)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    dup_count = sum(len(r.get("duplicates", [])) for r in results)
    queued_count = sum(len(r.get("queued", [])) for r in results)
    assert queued_count == 1
    assert dup_count == 1


@pytest.mark.unit
def test_tv_pre_thaw_next_episode(client: TestClient, webhook_token, plex_paths, monkeypatch):
    hot_dir, cold_dir, _ = plex_paths
    season = cold_dir / "Show"
    season.mkdir()
    e3 = season / "Show.S01E03.mkv"
    e4 = season / "Show.S01E04.mkv"
    e3.write_bytes(b"3")
    e4.write_bytes(b"4")
    monkeypatch.setattr(settings, "playback_webhook_pre_thaw_next_episodes", 1)

    with patch.object(playback_thaw_queue, "enqueue") as mock_enqueue:
        mock_enqueue.return_value = ([str(e3), str(e4)], [], [])
        response = client.post(
            f"/api/v1/webhooks/playback?token={webhook_token}",
            json={
                "action": "play",
                "file": str(e3),
                "media_type": "episode",
                "season_num": 1,
                "episode_num": 3,
            },
        )
    assert response.status_code == 202
    queued_paths = mock_enqueue.call_args[0][0]
    assert len(queued_paths) == 2
    assert queued_paths[1].name == "Show.S01E04.mkv"
