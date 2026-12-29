"""Alembic migration for Plex integration fields."""

from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

script = ScriptDirectory.from_config(Config("alembic.ini"))
HEAD_REVISION = script.get_current_head()
PRIOR_REVISION = "d9e5f3a2b8c1"


@pytest.fixture
def alembic_config(tmp_path):
    ini_path = Path("alembic.ini").absolute()
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(Path("alembic").absolute()))
    db_path = tmp_path / "plex_migration.db"
    db_url = f"sqlite:///{db_path}"
    return cfg, db_url


def _prior_schema_engine(cfg, db_url) -> sa.Engine:
    from sqlalchemy.orm import sessionmaker

    from app.database import init_db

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


def test_upgrade_from_prior_revision_adds_plex_fields(alembic_config):
    cfg, db_url = alembic_config

    with patch("app.config.Settings.database_url", new_callable=PropertyMock, return_value=db_url):
        engine = _prior_schema_engine(cfg, db_url)

        inspector = sa.inspect(engine)
        inv_cols = {col["name"] for col in inspector.get_columns("file_inventory")}
        assert "plex_added_at" not in inv_cols

        command.upgrade(cfg, "head")

        inspector = sa.inspect(engine)
        inv_cols = {col["name"] for col in inspector.get_columns("file_inventory")}
        meta_cols = {col["name"] for col in inspector.get_columns("instance_metadata")}
        assert "plex_added_at" in inv_cols
        assert "plex_enabled" in meta_cols

        command.downgrade(cfg, PRIOR_REVISION)
        inspector = sa.inspect(engine)
        inv_cols = {col["name"] for col in inspector.get_columns("file_inventory")}
        assert "plex_added_at" not in inv_cols