"""Rename the conversation-metadata table and stored names to Zof Neutral.

Revision ID: zn1a2b3c4d5e
Revises: 6f11a0d98172

Applied migrations stay immutable, so the project rename reaches existing
databases here: the metadata table and any index or constraint carrying the old
name, conversation label keys, the offline-runner sentinel, and policy handler
module paths.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import sqlalchemy as sa
from alembic import op

from zof_neutral.db.compression import CompressedText

revision: str = "zn1a2b3c4d5e"
down_revision: str | None = "6f11a0d98172"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_TABLE = "omnigent_conversation_metadata"
_NEW_TABLE = "zof_neutral_conversation_metadata"
_OLD_RUNNER = "__omnigent_migrated_offline_runner__"
_NEW_RUNNER = "__zof_neutral_migrated_offline_runner__"
_OLD_LABEL_PREFIX = "omnigent."
_NEW_LABEL_PREFIX = "zof_neutral."
_OLD_PROJECT_LABEL = "omni_project"
_NEW_PROJECT_LABEL = "zof_neutral_project"
_OLD_MODULE_PREFIX = "omnigent."
_NEW_MODULE_PREFIX = "zof_neutral."

_LABELS = sa.table(
    "conversation_labels",
    sa.column("workspace_id", sa.BigInteger),
    sa.column("conversation_id", sa.LargeBinary),
    sa.column("key", sa.String),
)
_POLICIES = sa.table(
    "policies",
    sa.column("workspace_id", sa.BigInteger),
    sa.column("id", sa.LargeBinary),
    sa.column("handler", CompressedText()),
)


def _old_to_new_label(key: str) -> str | None:
    if key == _OLD_PROJECT_LABEL:
        return _NEW_PROJECT_LABEL
    if key.startswith(_OLD_LABEL_PREFIX):
        return _NEW_LABEL_PREFIX + key[len(_OLD_LABEL_PREFIX) :]
    return None


def _new_to_old_label(key: str) -> str | None:
    if key == _NEW_PROJECT_LABEL:
        return _OLD_PROJECT_LABEL
    if key.startswith(_NEW_LABEL_PREFIX):
        return _OLD_LABEL_PREFIX + key[len(_NEW_LABEL_PREFIX) :]
    return None


def _rename_table(source: str, target: str) -> None:
    """Rename the table and the PK, index and constraint names that embed *source*."""
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if source not in tables or target in tables:
        return  # already renamed (an interrupted run) or a fresh schema
    op.rename_table(source, target)
    dialect = bind.dialect.name
    if dialect == "sqlite":
        return  # SQLite renames its implicit indexes with the table
    inspector = sa.inspect(bind)
    pk = inspector.get_pk_constraint(target).get("name")
    named = [pk] + [
        item["name"]
        for item in (
            *inspector.get_unique_constraints(target),
            *inspector.get_check_constraints(target),
        )
    ]
    quote = bind.dialect.identifier_preparer.quote
    for name in named:
        if name and source in name and dialect != "mysql":
            new = name.replace(source, target)
            op.execute(
                f"ALTER TABLE {quote(target)} RENAME CONSTRAINT {quote(name)} TO {quote(new)}"
            )
    for index in inspector.get_indexes(target):
        name = index["name"]
        if name and source in name:
            new = name.replace(source, target)
            if dialect == "mysql":
                op.execute(
                    f"ALTER TABLE {quote(target)} RENAME INDEX {quote(name)} TO {quote(new)}"
                )
            else:
                op.execute(f"ALTER INDEX {quote(name)} RENAME TO {quote(new)}")


def _rewrite_label_keys(mapping: Callable[[str], str | None], candidates: list[str]) -> None:
    """Rename label keys; when both names exist on a conversation, the new one wins."""
    bind = op.get_bind()
    prefix = candidates[0]
    rows = bind.execute(
        sa.select(_LABELS.c.workspace_id, _LABELS.c.conversation_id, _LABELS.c.key).where(
            sa.or_(_LABELS.c.key.like(prefix + "%"), _LABELS.c.key == candidates[1])
        )
    ).all()
    for workspace_id, conversation_id, key in rows:
        new_key = mapping(key)
        if new_key is None:
            continue
        same_row = sa.and_(
            _LABELS.c.workspace_id == workspace_id,
            _LABELS.c.conversation_id == conversation_id,
        )
        taken = bind.execute(
            sa.select(sa.func.count())
            .select_from(_LABELS)
            .where(same_row, _LABELS.c.key == new_key)
        ).scalar_one()
        if taken:
            bind.execute(sa.delete(_LABELS).where(same_row, _LABELS.c.key == key))
        else:
            bind.execute(
                sa.update(_LABELS).where(same_row, _LABELS.c.key == key).values(key=new_key)
            )


def _rewrite_policy_handlers(old: str, new: str) -> None:
    """Point stored policy handlers at the renamed package."""
    bind = op.get_bind()
    for workspace_id, policy_id, handler in bind.execute(
        sa.select(_POLICIES.c.workspace_id, _POLICIES.c.id, _POLICIES.c.handler)
    ).all():
        if isinstance(handler, str) and handler.startswith(old):
            bind.execute(
                sa.update(_POLICIES)
                .where(_POLICIES.c.workspace_id == workspace_id, _POLICIES.c.id == policy_id)
                .values(handler=new + handler[len(old) :])
            )


def _rewrite_runner_sentinel(old: str, new: str) -> None:
    """Rewrite the offline-runner sentinel wherever a ``runner_id`` column holds it."""
    inspector = sa.inspect(op.get_bind())
    for table in ("conversations", _NEW_TABLE):
        if table not in inspector.get_table_names():
            continue
        if not any(column["name"] == "runner_id" for column in inspector.get_columns(table)):
            continue
        op.execute(
            sa.text(f"UPDATE {table} SET runner_id = :new WHERE runner_id = :old").bindparams(
                new=new, old=old
            )
        )


def upgrade() -> None:
    """Rename the table, then the stored names that reference the old package."""
    _rename_table(_OLD_TABLE, _NEW_TABLE)
    _rewrite_label_keys(_old_to_new_label, [_OLD_LABEL_PREFIX, _OLD_PROJECT_LABEL])
    _rewrite_runner_sentinel(_OLD_RUNNER, _NEW_RUNNER)
    _rewrite_policy_handlers(_OLD_MODULE_PREFIX, _NEW_MODULE_PREFIX)


def downgrade() -> None:
    """Restore the previous table and stored names."""
    _rewrite_policy_handlers(_NEW_MODULE_PREFIX, _OLD_MODULE_PREFIX)
    _rewrite_runner_sentinel(_NEW_RUNNER, _OLD_RUNNER)
    _rewrite_label_keys(_new_to_old_label, [_NEW_LABEL_PREFIX, _NEW_PROJECT_LABEL])
    _rename_table(_NEW_TABLE, _OLD_TABLE)
