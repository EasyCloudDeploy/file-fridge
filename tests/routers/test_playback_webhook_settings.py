"""API and auth tests for UI-managed playback webhook settings."""

from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ColdStorageLocation, InstanceMetadata, MonitoredPath, User
from app.security import hash_password
from app.services import instance_config_service as instance_config_module
from app.services.instance_config_service import instance_config_service
from app.services.playback_thaw_queue import playback_thaw_queue

PLAYBACK_SETTINGS_FIELDS = (
    "playback_webhook_token",
    "playback_webhook_incoming_path_prefix",
    "playback_webhook_local_path_prefix",
    "playback_webhook_pre_thaw_next_episodes",
)


def _settings_without_playback_env_lock(monkeypatch) -> None:
    """Clear playback webhook env/os.environ overrides for DB-only tests."""
    monkeypatch.delenv("PLAYBACK_WEBHOOK_TOKEN", raising=False)
    monkeypatch.delenv("PLAYBACK_WEBHOOK_INCOMING_PATH_PREFIX", raising=False)
    monkeypatch.delenv("PLAYBACK_WEBHOOK_LOCAL_PATH_PREFIX", raising=False)
    monkeypatch.delenv("PLAYBACK_WEBHOOK_PRE_THAW_NEXT_EPISODES", raising=False)
    cleared = settings.model_copy(
        update={
            "playback_webhook_token": None,
            "playback_webhook_incoming_path_prefix": None,
            "playback_webhook_local_path_prefix": None,
        }
    )
    fields_set = {name for name in cleared.model_fields_set if name not in PLAYBACK_SETTINGS_FIELDS}
    object.__setattr__(cleared, "__pydantic_fields_set__", fields_set)
    monkeypatch.setattr(instance_config_module, "settings", cleared)


@pytest.fixture
def notifier_client(client: TestClient, db_session: Session):
    username = "notifier_manager"
    password = "password123"
    user = User(
        username=username,
        password_hash=hash_password(password),
        roles=["manager"],
    )
    db_session.add(user)
    db_session.commit()

    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    token = response.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def viewer_client(client: TestClient, db_session: Session):
    username = "viewer_only"
    password = "password123"
    user = User(
        username=username,
        password_hash=hash_password(password),
        roles=["viewer"],
    )
    db_session.add(user)
    db_session.commit()

    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    token = response.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def db_playback_token(db_session: Session):
    token = "db-stored-webhook-secret-value"
    metadata = db_session.query(InstanceMetadata).first()
    if metadata is None:
        metadata = InstanceMetadata(instance_uuid="test-instance-uuid")
        db_session.add(metadata)
    metadata.playback_webhook_token = token
    db_session.commit()
    return token


@pytest.fixture
def clear_playback_webhook_token_config(monkeypatch):
    _settings_without_playback_env_lock(monkeypatch)


@pytest.fixture
def playback_db_only_env(monkeypatch):
    """Clear playback webhook env and settings so DB-backed config is used."""
    _settings_without_playback_env_lock(monkeypatch)


@pytest.fixture
def dotenv_locked_playback_token(monkeypatch):
    """Simulate pydantic-settings loading token from .env without os.environ."""
    _settings_without_playback_env_lock(monkeypatch)
    locked = settings.model_copy(update={"playback_webhook_token": "dotenv-only-token"})
    monkeypatch.setattr(instance_config_module, "settings", locked)


@pytest.mark.unit
class TestPlaybackWebhookSettingsApi:
    def test_get_never_returns_plaintext_token(self, notifier_client, db_playback_token):
        response = notifier_client.get("/api/v1/settings/playback-webhook")
        assert response.status_code == 200
        body = response.text
        assert db_playback_token not in body
        data = response.json()
        assert data["token_configured"] is True
        assert data["token_source"] == "db"
        assert "token" not in data

    def test_viewer_forbidden(self, viewer_client):
        response = viewer_client.get("/api/v1/settings/playback-webhook")
        assert response.status_code == 403

    @pytest.mark.usefixtures("clear_playback_webhook_token_config")
    def test_rotate_returns_token_once_with_no_store(self, notifier_client):
        response = notifier_client.post("/api/v1/settings/playback-webhook/token/rotate")
        assert response.status_code == 200
        assert response.headers.get("cache-control") == "no-store"
        assert response.headers.get("pragma") == "no-cache"
        token = response.json()["token"]
        assert token
        assert len(token) > 20

        get_resp = notifier_client.get("/api/v1/settings/playback-webhook")
        assert token not in get_resp.text

    def test_rotate_blocked_when_env_token(self, notifier_client, monkeypatch):
        monkeypatch.setenv("PLAYBACK_WEBHOOK_TOKEN", "env-secret-token")
        response = notifier_client.post("/api/v1/settings/playback-webhook/token/rotate")
        assert response.status_code == 400
        assert "PLAYBACK_WEBHOOK_TOKEN" in response.json()["detail"]

    @pytest.mark.usefixtures("clear_playback_webhook_token_config", "db_playback_token")
    def test_delete_clears_db_token(self, notifier_client, db_session):
        response = notifier_client.delete("/api/v1/settings/playback-webhook/token")
        assert response.status_code == 200
        assert instance_config_service.get_playback_webhook_token(db_session) is None

    def test_put_validates_pre_thaw_range(self, notifier_client):
        response = notifier_client.put(
            "/api/v1/settings/playback-webhook",
            json={
                "incoming_path_prefix": "/in",
                "local_path_prefix": "/out",
                "pre_thaw_next_episodes": 9,
            },
        )
        assert response.status_code == 422

    def test_put_rejects_null_bytes(self, notifier_client):
        response = notifier_client.put(
            "/api/v1/settings/playback-webhook",
            json={
                "incoming_path_prefix": "/bad\x00path",
                "local_path_prefix": "/ok",
                "pre_thaw_next_episodes": 1,
            },
        )
        assert response.status_code == 400

    def test_put_rejects_bool_pre_thaw(self, notifier_client):
        response = notifier_client.put(
            "/api/v1/settings/playback-webhook",
            json={
                "incoming_path_prefix": "/in",
                "local_path_prefix": "/out",
                "pre_thaw_next_episodes": True,
            },
        )
        assert response.status_code == 422

    def test_dotenv_token_locks_settings_api(self, notifier_client, dotenv_locked_playback_token):
        response = notifier_client.get("/api/v1/settings/playback-webhook")
        assert response.status_code == 200
        data = response.json()
        assert data["is_token_env_configured"] is True
        assert data["can_edit_token"] is False
        assert data["token_source"] == "env"

        assert notifier_client.delete("/api/v1/settings/playback-webhook/token").status_code == 400
        rotate = notifier_client.post("/api/v1/settings/playback-webhook/token/rotate")
        assert rotate.status_code == 400


@pytest.mark.unit
class TestPlaybackWebhookTokenDecryption:
    @pytest.mark.usefixtures("clear_playback_webhook_token_config")
    def test_garbage_stored_token_fails_closed(self, client: TestClient, db_session: Session):
        stored_value = "not-valid-fernet-ciphertext-garbage"
        metadata = db_session.query(InstanceMetadata).first()
        if metadata is None:
            metadata = InstanceMetadata(instance_uuid="decrypt-test")
            db_session.add(metadata)
        metadata.playback_webhook_token_encrypted = stored_value
        db_session.commit()

        assert metadata.playback_webhook_token is None

        response = client.post(
            f"/api/v1/webhooks/playback?token={stored_value}",
            json={"action": "play", "file": "/tmp/x.mkv", "media_type": "movie"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.usefixtures("clear_playback_webhook_token_config")
    def test_wrong_fernet_key_ciphertext_fails_closed(
        self, client: TestClient, db_session: Session
    ):
        other_cipher = Fernet(Fernet.generate_key())
        ciphertext = other_cipher.encrypt(b"foreign-key-secret").decode()

        metadata = db_session.query(InstanceMetadata).first()
        if metadata is None:
            metadata = InstanceMetadata(instance_uuid="decrypt-test-2")
            db_session.add(metadata)
        metadata.playback_webhook_token_encrypted = ciphertext
        db_session.commit()

        assert metadata.playback_webhook_token is None

        response = client.post(
            f"/api/v1/webhooks/playback?token={ciphertext}",
            json={"action": "play", "file": "/tmp/x.mkv", "media_type": "movie"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.unit
class TestPlaybackWebhookDbTokenAuth:
    @pytest.mark.usefixtures("clear_playback_webhook_token_config", "db_playback_token")
    def test_query_token_auth(self, client: TestClient, db_playback_token):
        cold_dir = Path("/tmp/ff_test_cold")
        cold_dir.mkdir(exist_ok=True, parents=True)
        cold_file = cold_dir / "movie.mkv"
        cold_file.write_bytes(b"x")

        with patch.object(playback_thaw_queue, "enqueue", return_value=([], [], [])):
            response = client.post(
                f"/api/v1/webhooks/playback?token={db_playback_token}",
                json={
                    "action": "play",
                    "file": str(cold_file),
                    "media_type": "movie",
                    "title": "t",
                },
            )
        assert response.status_code in (200, 202)

    @pytest.mark.usefixtures("clear_playback_webhook_token_config", "db_playback_token")
    def test_header_token_auth(self, client: TestClient, db_playback_token):
        with patch.object(playback_thaw_queue, "enqueue", return_value=([], [], [])):
            response = client.post(
                "/api/v1/webhooks/playback",
                headers={"X-Playback-Webhook-Token": db_playback_token},
                json={"action": "play", "file": "/nonexistent/movie.mkv", "media_type": "movie"},
            )
        assert response.status_code in (200, 202)

    def test_env_token_overrides_db(self, client: TestClient, db_playback_token, monkeypatch):
        monkeypatch.setenv("PLAYBACK_WEBHOOK_TOKEN", "env-override-token")
        locked = settings.model_copy(update={"playback_webhook_token": "env-override-token"})
        monkeypatch.setattr(instance_config_module, "settings", locked)
        with patch.object(playback_thaw_queue, "enqueue", return_value=([], [], [])):
            ok = client.post(
                "/api/v1/webhooks/playback?token=env-override-token",
                json={"action": "play", "file": "/tmp/x.mkv", "media_type": "movie"},
            )
            bad = client.post(
                f"/api/v1/webhooks/playback?token={db_playback_token}",
                json={"action": "play", "file": "/tmp/x.mkv", "media_type": "movie"},
            )
        assert ok.status_code in (200, 202)
        assert bad.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.fixture
def live_playback_path_setup(db_session: Session, tmp_path):
    hot_dir = tmp_path / "hot"
    cold_dir = tmp_path / "cold"
    hot_dir.mkdir()
    cold_dir.mkdir()
    cold_file = cold_dir / "Show.S01E01.mkv"
    cold_file.write_bytes(b"cold")

    cold_loc = ColdStorageLocation(name="ColdLive", path=str(cold_dir))
    db_session.add(cold_loc)
    db_session.flush()
    monitored = MonitoredPath(
        name="MediaLive",
        source_path=str(hot_dir),
        operation_type="move",
        enabled=True,
    )
    monitored.storage_locations.append(cold_loc)
    db_session.add(monitored)
    db_session.commit()
    return cold_dir, cold_file


@pytest.mark.unit
@pytest.mark.usefixtures("playback_db_only_env", "db_playback_token")
def test_live_path_prefix_from_db_without_restart(
    client: TestClient,
    notifier_client,
    db_playback_token,
    live_playback_path_setup,
):
    cold_dir, cold_file = live_playback_path_setup
    incoming = "/plex/container"
    notifier_client.put(
        "/api/v1/settings/playback-webhook",
        json={
            "incoming_path_prefix": incoming,
            "local_path_prefix": str(cold_dir.parent),
            "pre_thaw_next_episodes": 0,
        },
    )

    webhook_path = f"{incoming}/cold/Show.S01E01.mkv"
    with patch.object(
        playback_thaw_queue, "enqueue", return_value=([str(cold_file)], [], [])
    ) as mock_enqueue:
        response = client.post(
            f"/api/v1/webhooks/playback?token={db_playback_token}",
            json={"action": "play", "file": webhook_path, "media_type": "episode", "title": "Ep"},
        )
    assert response.status_code in (200, 202)
    mock_enqueue.assert_called_once()
