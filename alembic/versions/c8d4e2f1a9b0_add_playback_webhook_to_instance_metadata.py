"""add_playback_webhook_to_instance_metadata

Revision ID: c8d4e2f1a9b0
Revises: 7377f34fc6a3
Create Date: 2026-12-26 16:55:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "c8d4e2f1a9b0"
down_revision: Union[str, None] = "7377f34fc6a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "instance_metadata" not in tables:
        return

    columns = {column["name"] for column in inspector.get_columns("instance_metadata")}

    with op.batch_alter_table("instance_metadata") as batch_op:
        if "playback_webhook_token" not in columns:
            batch_op.add_column(sa.Column("playback_webhook_token", sa.String(), nullable=True))
        if "playback_webhook_incoming_path_prefix" not in columns:
            batch_op.add_column(
                sa.Column("playback_webhook_incoming_path_prefix", sa.String(), nullable=True)
            )
        if "playback_webhook_local_path_prefix" not in columns:
            batch_op.add_column(
                sa.Column("playback_webhook_local_path_prefix", sa.String(), nullable=True)
            )
        if "playback_webhook_pre_thaw_next_episodes" not in columns:
            batch_op.add_column(
                sa.Column("playback_webhook_pre_thaw_next_episodes", sa.Integer(), nullable=True)
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "instance_metadata" not in tables:
        return

    columns = {column["name"] for column in inspector.get_columns("instance_metadata")}

    with op.batch_alter_table("instance_metadata") as batch_op:
        if "playback_webhook_pre_thaw_next_episodes" in columns:
            batch_op.drop_column("playback_webhook_pre_thaw_next_episodes")
        if "playback_webhook_local_path_prefix" in columns:
            batch_op.drop_column("playback_webhook_local_path_prefix")
        if "playback_webhook_incoming_path_prefix" in columns:
            batch_op.drop_column("playback_webhook_incoming_path_prefix")
        if "playback_webhook_token" in columns:
            batch_op.drop_column("playback_webhook_token")