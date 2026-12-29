"""API tests for optional Plex Media Server settings."""

from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import InstanceMetadata, User
from app.security import hash_password
from app.services import instance_config_service as instance_config_module
from app.services.instance_config_service import instance_config_service

PLEX_SETTINGS_FIELDS = (
    "plex_enabled",
    "plex_url",
    "plex_token",
    "plex_sync_interval_minutes",
    "plex_incoming_path_prefix",
    "plex_local_path_prefix",
    "plex_keep_hot_collections",
    "plex_keep_hot_labels",
    "plex_protect_on_deck",
    "plex_protect_active_sessions",
)

PLEX_ADMIN_PATHS = (
    ("GET", "/api/v1/settings/plex"),
    ("PUT", "/api/v1/settings/plex"),
    ("DELETE", "/api/v1/settings/plex/token"),
    ("POST", "/api/v1/settings/plex/test"),
    ("POST", "/api/v1/settings/plex/sync"),
)


def _clear_plex_env(monkeypatch) -> None:
    for name in (
        "PLEX_ENABLED",
        "PLEX_URL",
        "PLEX_TOKEN",
        "PLEX_SYNC_INTERVAL_MINUTES",
        "PLEX_INCOMING_PATH_PREFIX",
        "PLEX_LOCAL_PATH_PREFIX",
        "PLEX_KEEP_HOT_COLLECTIONS",
        "PLEX_KEEP_HOT_LABELS",
        "PLEX_PROTECT_ON_DECK",
        "PLEX_PROTECT_ACTIVE_SESSIONS",
    ):
        monkeypatch.delenv(name, raising=False)
    cleared = settings.model_copy(
        update={
            "plex_enabled": False,
            "plex_url": None,
            "plex_token": None,
        }
    )
    fields_set = {name for name in cleared.model_fields_set if name not in PLEX_SETTINGS_FIELDS}
    object.__setattr__(cleared, "__pydantic_fields_set__", fields_set)
    monkeypatch.setattr(instance_config_module, "settings", cleared)


@pytest.fixture
def admin_client(client: TestClient, db_session: Session):
    user = User(
        username="plex_admin",
        password_hash=hash_password("password123"),
        roles=["admin"],
    )
    db_session.add(user)
    db_session.commit()
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "plex_admin", "password": "password123"},
    )
    token = response.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def manager_client(client: TestClient, db_session: Session):
    user = User(
        username="plex_manager",
        password_hash=hash_password("password123"),
        roles=["manager"],
    )
    db_session.add(user)
    db_session.commit()
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "plex_manager", "password": "password123"},
    )
    token = response.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def viewer_client(client: TestClient, db_session: Session):
    user = User(
        username="plex_viewer",
        password_hash=hash_password("password123"),
        roles=["viewer"],
    )
    db_session.add(user)
    db_session.commit()
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "plex_viewer", "password": "password123"},
    )
    token = response.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def test_plex_settings_viewer_forbidden(viewer_client, clear_plex_env):
    assert viewer_client.get("/api/v1/settings/plex").status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("method,path", PLEX_ADMIN_PATHS)
def test_plex_settings_manager_forbidden(manager_client, clear_plex_env, method, path):
    if method == "GET":
        response = manager_client.get(path)
    elif method == "PUT":
        response = manager_client.put(path, json={"plex_enabled": True})
    elif method == "DELETE":
        response = manager_client.delete(path)
    else:
        response = manager_client.post(path)
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_plex_settings_admin_get(admin_client, clear_plex_env, monkeypatch):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    response = admin_client.get("/api/v1/settings/plex")
    assert response.status_code == status.HTTP_200_OK
    assert "plex_token" not in response.json()
    assert response.headers.get("Cache-Control") == "no-store"


def test_plex_token_encryption_and_clear(admin_client, db_session, clear_plex_env, monkeypatch):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    put = admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_enabled": True,
            "plex_url": "http://127.0.0.1:32400",
            "plex_token": "secret-plex-token",
            "plex_sync_interval_minutes": 30,
        },
    )
    assert put.status_code == status.HTTP_200_OK

    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_token_encrypted
    assert metadata.plex_token_encrypted != "secret-plex-token"
    assert metadata.plex_token == "secret-plex-token"

    get_resp = admin_client.get("/api/v1/settings/plex")
    body = get_resp.json()
    assert body["token_configured"] is True
    assert body["token_source"] == "db"

    delete = admin_client.delete("/api/v1/settings/plex/token")
    assert delete.status_code == status.HTTP_200_OK
    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_token_encrypted is None


def test_plex_token_decrypt_fail_closed(db_session, clear_plex_env):
    other_cipher = Fernet(Fernet.generate_key())
    ciphertext = other_cipher.encrypt(b"foreign-plex-token").decode()

    metadata = db_session.query(InstanceMetadata).first()
    if metadata is None:
        metadata = InstanceMetadata(instance_uuid="test-uuid")
        db_session.add(metadata)
    metadata.plex_token_encrypted = ciphertext
    db_session.commit()

    assert metadata.plex_token is None
    assert instance_config_service.get_plex_token(db_session) is None


def test_plex_env_override(monkeypatch, admin_client, db_session, clear_plex_env):
    monkeypatch.setenv("PLEX_TOKEN", "env-plex-token")
    monkeypatch.setenv("PLEX_URL", "https://plex.example:32400")
    monkeypatch.setenv("PLEX_ENABLED", "true")

    info = instance_config_service.get_plex_settings_info(db_session)
    assert info["is_token_env_configured"] is True
    assert info["can_edit_token"] is False
    assert instance_config_service.get_plex_token(db_session) == "env-plex-token"

    delete = admin_client.delete("/api/v1/settings/plex/token")
    assert delete.status_code == status.HTTP_400_BAD_REQUEST


@patch("app.services.plex_client.PlexClient.test_connection")
def test_plex_test_endpoint(mock_test, admin_client, clear_plex_env, monkeypatch):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_enabled": True,
            "plex_url": "http://127.0.0.1:32400",
            "plex_token": "tok",
            "plex_sync_interval_minutes": 60,
        },
    )
    mock_test.return_value = {"version": "1.2.3", "machine_identifier": "abc", "platform": "Linux"}
    response = admin_client.post("/api/v1/settings/plex/test")
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["ok"] is True
    assert data["version"] == "1.2.3"
    assert "tok" not in response.text


@patch("app.services.plex_sync_service.PlexSyncService.sync_metadata")
def test_plex_sync_endpoint(mock_sync, admin_client, clear_plex_env, monkeypatch):
    from app.services.plex_sync_service import PlexSyncResult

    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_enabled": True,
            "plex_url": "http://127.0.0.1:32400",
            "plex_token": "tok",
            "plex_sync_interval_minutes": 60,
        },
    )
    mock_sync.return_value = PlexSyncResult(
        matched_files_updated=2,
        protected_keep_hot=1,
        protected_on_deck=1,
        sections_scanned=1,
    )
    response = admin_client.post("/api/v1/settings/plex/sync")
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["matched_files_updated"] == 2


def test_plex_put_token_only_preserves_url(admin_client, db_session, clear_plex_env, monkeypatch):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_enabled": True,
            "plex_url": "http://127.0.0.1:32400",
            "plex_sync_interval_minutes": 45,
        },
    )
    response = admin_client.put("/api/v1/settings/plex", json={"plex_token": "only-token"})
    assert response.status_code == status.HTTP_200_OK
    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_url == "http://127.0.0.1:32400"
    assert metadata.plex_sync_interval_minutes == 45
    assert metadata.plex_token == "only-token"


def test_plex_origin_change_clears_db_token_when_omitted(
    admin_client, db_session, clear_plex_env, monkeypatch
):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_enabled": True,
            "plex_url": "http://127.0.0.1:32400",
            "plex_token": "stored-token",
        },
    )
    response = admin_client.put(
        "/api/v1/settings/plex",
        json={"plex_url": "http://192.168.1.50:32400"},
    )
    assert response.status_code == status.HTTP_200_OK
    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_url == "http://192.168.1.50:32400"
    assert metadata.plex_token is None


def test_plex_origin_change_keeps_new_token_when_supplied(
    admin_client, db_session, clear_plex_env, monkeypatch
):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_enabled": True,
            "plex_url": "http://127.0.0.1:32400",
            "plex_token": "old-token",
        },
    )
    response = admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_url": "http://192.168.1.51:32400",
            "plex_token": "new-token",
        },
    )
    assert response.status_code == status.HTTP_200_OK
    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_token == "new-token"


def test_plex_two_step_clear_then_set_clears_db_token_bypass_blocked(
    admin_client, db_session, clear_plex_env, monkeypatch
):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    admin_client.put(
        "/api/v1/settings/plex",
        json={
            "plex_enabled": True,
            "plex_url": "http://127.0.0.1:32400",
            "plex_token": "stored-token",
        },
    )
    clear_resp = admin_client.put("/api/v1/settings/plex", json={"plex_url": ""})
    assert clear_resp.status_code == status.HTTP_200_OK
    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_url is None
    assert metadata.plex_token is None

    set_resp = admin_client.put(
        "/api/v1/settings/plex",
        json={"plex_url": "https://attacker.example"},
    )
    assert set_resp.status_code == status.HTTP_200_OK
    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_url == "https://attacker.example"
    assert metadata.plex_token is None


def test_plex_set_url_with_existing_db_token_clears_without_resupply(
    admin_client, db_session, clear_plex_env, monkeypatch
):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    admin_client.put(
        "/api/v1/settings/plex",
        json={"plex_enabled": True, "plex_token": "orphan-token"},
    )
    response = admin_client.put(
        "/api/v1/settings/plex",
        json={"plex_url": "https://plex.home.example"},
    )
    assert response.status_code == status.HTTP_200_OK
    metadata = db_session.query(InstanceMetadata).first()
    assert metadata.plex_url == "https://plex.home.example"
    assert metadata.plex_token is None


def test_plex_clear_url_rejected_with_env_token(
    admin_client, db_session, clear_plex_env, monkeypatch
):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    monkeypatch.setenv("PLEX_TOKEN", "env-only-token")
    metadata = db_session.query(InstanceMetadata).first()
    if metadata is None:
        metadata = InstanceMetadata(instance_uuid="uuid-env-clear")
        db_session.add(metadata)
    metadata.plex_enabled = True
    metadata.plex_url = "http://127.0.0.1:32400"
    db_session.commit()

    response = admin_client.put("/api/v1/settings/plex", json={"plex_url": ""})
    assert response.status_code == status.HTTP_409_CONFLICT


def test_plex_set_url_rejected_with_env_token_when_no_url(
    admin_client, db_session, clear_plex_env, monkeypatch
):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    monkeypatch.setenv("PLEX_TOKEN", "env-only-token")
    metadata = db_session.query(InstanceMetadata).first()
    if metadata is None:
        metadata = InstanceMetadata(instance_uuid="uuid-env-set")
        db_session.add(metadata)
    metadata.plex_enabled = True
    metadata.plex_url = None
    db_session.commit()

    response = admin_client.put(
        "/api/v1/settings/plex",
        json={"plex_url": "https://attacker.example"},
    )
    assert response.status_code == status.HTTP_409_CONFLICT


def test_plex_origin_change_rejected_with_env_token(
    admin_client, db_session, clear_plex_env, monkeypatch
):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    monkeypatch.setenv("PLEX_TOKEN", "env-only-token")
    metadata = db_session.query(InstanceMetadata).first()
    if metadata is None:
        metadata = InstanceMetadata(instance_uuid="uuid-env-token")
        db_session.add(metadata)
    metadata.plex_enabled = True
    metadata.plex_url = "http://127.0.0.1:32400"
    db_session.commit()

    response = admin_client.put(
        "/api/v1/settings/plex",
        json={"plex_url": "http://192.168.1.52:32400"},
    )
    assert response.status_code == status.HTTP_409_CONFLICT


def test_plex_disabled_sync_rejected(admin_client, clear_plex_env, monkeypatch):
    monkeypatch.setattr(
        "app.routers.api.settings.scheduler_service.refresh_plex_sync_job",
        lambda: None,
    )
    response = admin_client.post("/api/v1/settings/plex/sync")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.fixture
def clear_plex_env(monkeypatch):
    _clear_plex_env(monkeypatch)
