"""add a display title to connector_tools

Revision ID: zd1a2b3c4d5e
Revises: zc1a2b3c4d5e

Adds an optional ``title`` column: the name a server gives a tool for people to read.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "zd1a2b3c4d5e"
down_revision: str | None = "zc1a2b3c4d5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add title to connector_tools."""
    op.add_column("connector_tools", sa.Column("title", sa.String(80), nullable=True))


def downgrade() -> None:
    """Remove title from connector_tools."""
    with op.batch_alter_table("connector_tools") as batch_op:
        batch_op.drop_column("title")
