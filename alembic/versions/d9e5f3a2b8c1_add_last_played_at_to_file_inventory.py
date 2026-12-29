"""add_last_played_at_to_file_inventory

Revision ID: d9e5f3a2b8c1
Revises: c8d4e2f1a9b0
Create Date: 2026-12-29 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "d9e5f3a2b8c1"
down_revision: Union[str, None] = "c8d4e2f1a9b0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "file_inventory" not in tables:
        return

    columns = {column["name"] for column in inspector.get_columns("file_inventory")}
    if "last_played_at" in columns:
        return

    with op.batch_alter_table("file_inventory") as batch_op:
        batch_op.add_column(sa.Column("last_played_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "file_inventory" not in tables:
        return

    columns = {column["name"] for column in inspector.get_columns("file_inventory")}
    if "last_played_at" not in columns:
        return

    with op.batch_alter_table("file_inventory") as batch_op:
        batch_op.drop_column("last_played_at")
