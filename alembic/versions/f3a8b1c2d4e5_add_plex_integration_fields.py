"""add_plex_integration_fields

Revision ID: f3a8b1c2d4e5
Revises: d9e5f3a2b8c1
Create Date: 2026-12-29 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "f3a8b1c2d4e5"
down_revision: Union[str, None] = "d9e5f3a2b8c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "instance_metadata" in tables:
        columns = {column["name"] for column in inspector.get_columns("instance_metadata")}
        with op.batch_alter_table("instance_metadata") as batch_op:
            if "plex_enabled" not in columns:
                batch_op.add_column(
                    sa.Column(
                        "plex_enabled",
                        sa.Boolean(),
                        nullable=False,
                        server_default=sa.text("'0'"),
                    )
                )
            if "plex_url" not in columns:
                batch_op.add_column(sa.Column("plex_url", sa.String(), nullable=True))
            if "plex_token" not in columns:
                batch_op.add_column(sa.Column("plex_token", sa.String(), nullable=True))
            if "plex_sync_interval_minutes" not in columns:
                batch_op.add_column(
                    sa.Column("plex_sync_interval_minutes", sa.Integer(), nullable=True)
                )
            if "plex_incoming_path_prefix" not in columns:
                batch_op.add_column(
                    sa.Column("plex_incoming_path_prefix", sa.String(), nullable=True)
                )
            if "plex_local_path_prefix" not in columns:
                batch_op.add_column(sa.Column("plex_local_path_prefix", sa.String(), nullable=True))
            if "plex_keep_hot_collections" not in columns:
                batch_op.add_column(
                    sa.Column("plex_keep_hot_collections", sa.String(), nullable=True)
                )
            if "plex_keep_hot_labels" not in columns:
                batch_op.add_column(sa.Column("plex_keep_hot_labels", sa.String(), nullable=True))
            if "plex_protect_on_deck" not in columns:
                batch_op.add_column(sa.Column("plex_protect_on_deck", sa.Boolean(), nullable=True))
            if "plex_protect_active_sessions" not in columns:
                batch_op.add_column(
                    sa.Column("plex_protect_active_sessions", sa.Boolean(), nullable=True)
                )

    if "file_inventory" in tables:
        columns = {column["name"] for column in inspector.get_columns("file_inventory")}
        with op.batch_alter_table("file_inventory") as batch_op:
            if "plex_added_at" not in columns:
                batch_op.add_column(
                    sa.Column("plex_added_at", sa.DateTime(timezone=True), nullable=True)
                )
            if "plex_view_count" not in columns:
                batch_op.add_column(sa.Column("plex_view_count", sa.Integer(), nullable=True))
            if "plex_keep_hot" not in columns:
                batch_op.add_column(
                    sa.Column(
                        "plex_keep_hot",
                        sa.Boolean(),
                        nullable=False,
                        server_default=sa.text("'0'"),
                    )
                )
            if "plex_on_deck" not in columns:
                batch_op.add_column(
                    sa.Column(
                        "plex_on_deck",
                        sa.Boolean(),
                        nullable=False,
                        server_default=sa.text("'0'"),
                    )
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "file_inventory" in tables:
        columns = {column["name"] for column in inspector.get_columns("file_inventory")}
        with op.batch_alter_table("file_inventory") as batch_op:
            for name in (
                "plex_on_deck",
                "plex_keep_hot",
                "plex_view_count",
                "plex_added_at",
            ):
                if name in columns:
                    batch_op.drop_column(name)

    if "instance_metadata" in tables:
        columns = {column["name"] for column in inspector.get_columns("instance_metadata")}
        with op.batch_alter_table("instance_metadata") as batch_op:
            for name in (
                "plex_protect_active_sessions",
                "plex_protect_on_deck",
                "plex_keep_hot_labels",
                "plex_keep_hot_collections",
                "plex_local_path_prefix",
                "plex_incoming_path_prefix",
                "plex_sync_interval_minutes",
                "plex_token",
                "plex_url",
                "plex_enabled",
            ):
                if name in columns:
                    batch_op.drop_column(name)
