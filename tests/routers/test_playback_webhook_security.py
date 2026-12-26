"""Security regression tests for playback webhook auth and input limits."""

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from jose import jwt

from app.config import settings
from app.models import User
from app.security import create_access_token, hash_password
from app.services.playback_thaw_queue import PlaybackThawQueue


def _tautulli_body(file_path: str) -> dict:
    return {"action": "play", "file": file_path, "media_type": "movie"}


@pytest.fixture
def webhook_token(monkeypatch):
    token = "test-playback-webhook-secret"
    monkeypatch.setattr(settings, "playback_webhook_token", token)
    return token


@pytest.mark.unit
def test_jwt_viewer_role_receives_403(client: TestClient, db_session):
    password = "viewerpass123"
    user = User(
        username="vieweronly",
        password_hash=hash_password(password),
        roles=["viewer"],
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()

    token = create_access_token(data={"sub": user.username, "roles": user.roles})
    response = client.post(
        "/api/v1/webhooks/playback",
        json=_tautulli_body("/mnt/cold/movie.mkv"),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403


@pytest.mark.unit
def test_jwt_inactive_user_receives_403(client: TestClient, db_session):
    user = User(
        username="inactiveuser",
        password_hash=hash_password("inactivepass123"),
        roles=["admin"],
        is_active=False,
    )
    db_session.add(user)
    db_session.commit()
    token = create_access_token(data={"sub": user.username, "roles": user.roles})
    response = client.post(
        "/api/v1/webhooks/playback",
        json=_tautulli_body("/mnt/cold/movie.mkv"),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403


@pytest.mark.unit
def test_jwt_deleted_user_receives_401(client: TestClient):
    token = create_access_token(data={"sub": "ghost-user", "roles": ["admin"]})
    response = client.post(
        "/api/v1/webhooks/playback",
        json=_tautulli_body("/mnt/cold/movie.mkv"),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 401


@pytest.mark.unit
def test_jwt_without_sub_receives_401(client: TestClient):
    now = datetime.now(tz=timezone.utc)
    token = jwt.encode(
        {"exp": now + timedelta(hours=1), "iat": now, "roles": ["admin"]},
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    response = client.post(
        "/api/v1/webhooks/playback",
        json=_tautulli_body("/mnt/cold/movie.mkv"),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 401


@pytest.mark.unit
def test_null_byte_in_query_token_returns_400(client: TestClient, webhook_token):
    response = client.post(
        "/api/v1/webhooks/playback?token=abc%00def",
        json=_tautulli_body("/mnt/cold/movie.mkv"),
    )
    assert response.status_code == 400


@pytest.mark.unit
def test_null_byte_in_file_path_returns_400(client: TestClient, webhook_token):
    response = client.post(
        f"/api/v1/webhooks/playback?token={webhook_token}",
        json=_tautulli_body("/mnt/cold/evil\x00.mkv"),
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_capped_request_byte_stream_rejects_oversized_body(monkeypatch):
    from fastapi import HTTPException

    from app.routers.api.webhooks import _capped_request_byte_stream

    monkeypatch.setattr(settings, "playback_webhook_max_body_bytes", 32)

    class _Req:
        async def stream(self):
            yield b"x" * 20
            yield b"y" * 20

    with pytest.raises(HTTPException) as exc_info:
        async for _chunk in _capped_request_byte_stream(_Req()):
            pass
    assert exc_info.value.status_code == 413


@pytest.mark.unit
def test_oversized_json_body_returns_413(client: TestClient, webhook_token, monkeypatch):
    monkeypatch.setattr(settings, "playback_webhook_max_body_bytes", 32)
    huge = "x" * 64
    response = client.post(
        f"/api/v1/webhooks/playback?token={webhook_token}",
        json={"action": "play", "file": "/mnt/cold/a.mkv", "note": huge},
    )
    assert response.status_code == 413


@pytest.mark.unit
def test_playback_thaw_queue_enforces_pending_cap():
    from pathlib import Path

    queue = PlaybackThawQueue(max_workers=1, max_pending=1)

    def worker(_path):
        return None

    with patch.object(queue._executor, "submit", return_value=None):
        queued1, _, dropped1 = queue.enqueue([Path("/a.mkv")], worker)
        queued2, _, dropped2 = queue.enqueue([Path("/b.mkv")], worker)

    assert len(queued1) == 1
    assert dropped2 == ["/b.mkv"]
    assert dropped1 == []
