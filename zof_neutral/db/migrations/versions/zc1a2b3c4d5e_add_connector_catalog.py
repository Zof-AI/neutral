"""add the connector catalog tables

Revision ID: zc1a2b3c4d5e
Revises: zn1a2b3c4d5e
Create Date: 2026-12-13 00:00:00.000000

Adds ``connectors``, ``connector_tools``, ``connector_rules`` and ``connector_events``.
Additive only: nothing reads them until the connector catalog ships, so deploying first
and downgrading are both safe. ``workspace_id`` leads every primary key, there are no
foreign keys (schema Rule R032), and ``connector_rules.rule`` has no CHECK on purpose so
an unreadable value stays storable and the resolver fails closed on it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "zc1a2b3c4d5e"
down_revision: str | None = "zn1a2b3c4d5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the four connector tables and their indexes."""
    op.create_table(
        "connectors",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(128), nullable=False),
        # CONNECTOR_KIND, CONNECTOR_SIGN_IN and CONNECTOR_SOURCE codes.
        sa.Column("kind", sa.SmallInteger(), nullable=False),
        sa.Column("title", sa.String(256), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("sign_in", sa.SmallInteger(), nullable=False),
        sa.Column("source", sa.SmallInteger(), nullable=False),
        sa.Column("template_id", sa.String(128), nullable=True),
        sa.Column("template_version", sa.String(64), nullable=True),
        sa.Column("shared_account", sa.Boolean(), nullable=False),
        sa.Column("egress_host", sa.String(255), nullable=True),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("tools_refreshed_at", sa.BigInteger(), nullable=True),
        sa.Column("last_ok_at", sa.BigInteger(), nullable=True),
        sa.Column("last_error_kind", sa.String(64), nullable=True),
        sa.Column("disabled", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_table(
        "connector_tools",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("connector_id", sa.String(128), nullable=False),
        sa.Column("name", sa.String(256), nullable=False),
        # CONNECTOR_TOOL_RISK code, NULL while unclassified.
        sa.Column("risk", sa.SmallInteger(), nullable=True),
        sa.Column("schema_sha256", sa.String(64), nullable=False),
        sa.Column("first_seen_at", sa.BigInteger(), nullable=False),
        sa.Column("needs_review", sa.Boolean(), nullable=False),
        sa.Column("removed", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "connector_id", "name"),
    )
    op.create_table(
        "connector_rules",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("connector_id", sa.String(128), nullable=False),
        sa.Column("tool", sa.String(256), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=True),
        sa.Column("rule", sa.String(64), nullable=False),
        sa.Column("set_by", sa.String(128), nullable=False),
        sa.Column("set_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "(scope = 'workspace' AND user_id IS NULL) "
            "OR (scope = 'user' AND user_id IS NOT NULL)",
            name="ck_connector_rules_scope_user",
        ),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_connector_rules_connector",
        "connector_rules",
        ["workspace_id", "connector_id", "tool"],
    )
    op.create_table(
        "connector_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("connector_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("detail_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_connector_events_connector",
        "connector_events",
        ["workspace_id", "connector_id", "id"],
    )


def downgrade() -> None:
    """Drop the four connector tables."""
    op.drop_index("ix_connector_events_connector", table_name="connector_events")
    op.drop_table("connector_events")
    op.drop_index("ix_connector_rules_connector", table_name="connector_rules")
    op.drop_table("connector_rules")
    op.drop_table("connector_tools")
    op.drop_table("connectors")
