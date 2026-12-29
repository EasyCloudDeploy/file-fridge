"""Regression: Alembic adds last_played_at on file_inventory."""

from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

script = ScriptDirectory.from_config(Config("alembic.ini"))
HEAD_REVISION = script.get_current_head()
PRIOR_REVISION = "c8d4e2f1a9b0"


@pytest.fixture
def alembic_config(tmp_path):
    ini_path = Path("alembic.ini").absolute()
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(Path("alembic").absolute()))
    db_path = tmp_path / "last_played_migration.db"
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


def test_upgrade_from_prior_revision_adds_last_played_at(alembic_config):
    cfg, db_url = alembic_config

    with patch("app.config.Settings.database_url", new_callable=PropertyMock, return_value=db_url):
        engine = _prior_schema_engine(cfg, db_url)

        inspector = sa.inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("file_inventory")}
        assert "last_played_at" not in columns

        command.upgrade(cfg, "head")

        inspector = sa.inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("file_inventory")}
        assert "last_played_at" in columns

        with engine.connect() as connection:
            version = connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        assert version == HEAD_REVISION
