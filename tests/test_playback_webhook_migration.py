"""Regression: Alembic adds playback webhook columns on upgraded databases."""

from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from alembic import command
from app.database import get_db, init_db
from app.main import app
from app.models import InstanceMetadata, User
from app.security import hash_password
from app.services.playback_thaw_queue import playback_thaw_queue

script = ScriptDirectory.from_config(Config("alembic.ini"))
HEAD_REVISION = script.get_current_head()
PRIOR_REVISION = "7377f34fc6a3"

PLAYBACK_COLUMNS = (
    "playback_webhook_token",
    "playback_webhook_incoming_path_prefix",
    "playback_webhook_local_path_prefix",
    "playback_webhook_pre_thaw_next_episodes",
)


@pytest.fixture
def alembic_config(tmp_path):
    ini_path = Path("alembic.ini").absolute()
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(Path("alembic").absolute()))
    db_path = tmp_path / "playback_migration.db"
    db_url = f"sqlite:///{db_path}"
    return cfg, db_url


def _prior_schema_engine(cfg, db_url) -> sa.Engine:
    """Full instance_metadata at head, then downgrade to drop playback columns."""
    with patch("app.config.Settings.database_url", new_callable=PropertyMock, return_value=db_url):
        engine = sa.create_engine(db_url)
        command.upgrade(cfg, "head")
        session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        with (
            patch("app.database.engine", engine),
            patch("app.database.SessionLocal", session_factory),
        ):
            init_db()
        command.downgrade(cfg, PRIOR_REVISION)
        return engine


def test_upgrade_from_prior_revision_adds_playback_webhook_columns(alembic_config):
    cfg, db_url = alembic_config

    with patch("app.config.Settings.database_url", new_callable=PropertyMock, return_value=db_url):
        engine = _prior_schema_engine(cfg, db_url)

        inspector = sa.inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("instance_metadata")}
        for name in PLAYBACK_COLUMNS:
            assert name not in columns

        command.upgrade(cfg, "head")

        inspector = sa.inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("instance_metadata")}
        for name in PLAYBACK_COLUMNS:
            assert name in columns

        with engine.connect() as connection:
            version = connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        assert version == HEAD_REVISION


def test_migrated_db_supports_playback_webhook_settings_and_endpoint(alembic_config):
    cfg, db_url = alembic_config

    with patch("app.config.Settings.database_url", new_callable=PropertyMock, return_value=db_url):
        engine = _prior_schema_engine(cfg, db_url)
        command.upgrade(cfg, "head")

        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

        session = SessionLocal()
        if session.query(InstanceMetadata).first() is None:
            session.add(InstanceMetadata(instance_uuid="migration-test-instance"))
            session.commit()

        manager = User(
            username="migration_mgr",
            password_hash=hash_password("password123"),
            roles=["manager"],
        )
        session.add(manager)
        session.commit()
        session.close()

        def override_get_db():
            db = SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            with TestClient(app) as client:
                login = client.post(
                    "/api/v1/auth/login",
                    json={"username": "migration_mgr", "password": "password123"},
                )
                assert login.status_code == 200
                client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"

                settings_resp = client.get("/api/v1/settings/playback-webhook")
                assert settings_resp.status_code == 200

                rotate = client.post("/api/v1/settings/playback-webhook/token/rotate")
                assert rotate.status_code == 200
                token = rotate.json()["token"]

                with patch.object(playback_thaw_queue, "enqueue", return_value=([], [], [])):
                    webhook = client.post(
                        f"/api/v1/webhooks/playback?token={token}",
                        json={"action": "play", "file": "/tmp/x.mkv", "media_type": "movie"},
                    )
                assert webhook.status_code in (200, 202)
        finally:
            app.dependency_overrides.pop(get_db, None)
