"""Upgrading a database built before the project rename keeps its data readable."""

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session

from zof_neutral.db.db_models import (
    SqlConversation,
    SqlConversationLabel,
    SqlConversationMetadata,
    SqlPolicy,
)
from zof_neutral.db.utils import _build_alembic_config, get_or_create_engine

_PRE_RENAME_HEAD = "6f11a0d98172"
_OLD = "om" + "nigent"
_OLD_PROJECT = "om" + "ni_project"  # spelled in pieces so the rename script leaves it
_HANDLER = "policies.builtins.safety.ask_on_os_tools"


def _insert_pre_rename_rows(connection: sa.Connection, conv: bytes, policy: bytes) -> None:
    connection.execute(
        sa.text(
            f"INSERT INTO {_OLD}_conversation_metadata (workspace_id, id, runner_id) "
            "VALUES (0, :id, :runner)"
        ),
        {"id": conv, "runner": f"__{_OLD}_migrated_offline_runner__"},
    )
    connection.execute(
        sa.text(
            "INSERT INTO conversations (workspace_id, id, created_at, updated_at, "
            "root_conversation_id, title) VALUES (0, :id, 1, 1, :id, 't')"
        ),
        {"id": conv},
    )
    for key, value in (
        (_OLD_PROJECT, "Payments"),
        (f"{_OLD}.pinned", "1"),
        ("color", "blue"),
    ):
        connection.execute(
            sa.text(
                "INSERT INTO conversation_labels (workspace_id, conversation_id, key, value, "
                "updated_at) VALUES (0, :id, :key, :value, 1)"
            ),
            {"id": conv, "key": key, "value": value},
        )
    connection.execute(
        sa.text(
            "INSERT INTO policies (workspace_id, id, name, created_at, type, scope, handler, "
            "name_cksum) VALUES (0, :id, 'ask', 1, 1, 1, :handler, :cksum)"
        ),
        {"id": policy, "handler": f"{_OLD}.{_HANDLER}".encode(), "cksum": b"\x01" * 16},
    )


def _table_names(connection: sa.Connection) -> set[str]:
    return set(sa.inspect(connection).get_table_names())


def test_upgrade_from_the_pre_rename_head_keeps_rows_and_renames_stored_names(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'pre-rename.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    conv, policy = uuid.uuid4().bytes, uuid.uuid4().bytes
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _PRE_RENAME_HEAD)
        assert f"{_OLD}_conversation_metadata" in _table_names(connection)
        _insert_pre_rename_rows(connection, conv, policy)

        command.upgrade(config, "head")
        tables = _table_names(connection)
        assert "zof_neutral_conversation_metadata" in tables
        assert f"{_OLD}_conversation_metadata" not in tables

        with Session(bind=connection) as session:
            metadata = session.get(SqlConversationMetadata, (0, str(uuid.UUID(bytes=conv))))
            assert metadata is not None
            assert metadata.runner_id == "__zof_neutral_migrated_offline_runner__"
            assert session.get(SqlConversation, (0, str(uuid.UUID(bytes=conv)))) is not None
            labels = {
                row.key: row.value
                for row in session.scalars(
                    sa.select(SqlConversationLabel).where(
                        SqlConversationLabel.conversation_id == str(uuid.UUID(bytes=conv))
                    )
                )
            }
            assert labels == {
                "zof_neutral_project": "Payments",
                "zof_neutral.pinned": "1",
                "color": "blue",
            }
            stored = session.get(SqlPolicy, (0, str(uuid.UUID(bytes=policy))))
            assert stored is not None
            assert stored.handler == f"zof_neutral.{_HANDLER}"

        command.downgrade(config, _PRE_RENAME_HEAD)
        assert f"{_OLD}_conversation_metadata" in _table_names(connection)
        keys = set(connection.execute(sa.text("SELECT key FROM conversation_labels")).scalars())
        assert keys == {_OLD_PROJECT, f"{_OLD}.pinned", "color"}
        runner = connection.execute(
            sa.text(f"SELECT runner_id FROM {_OLD}_conversation_metadata")
        ).scalar_one()
        assert runner == f"__{_OLD}_migrated_offline_runner__"

        command.upgrade(config, "head")
        assert "zof_neutral_conversation_metadata" in _table_names(connection)
        assert (
            connection.execute(
                sa.text("SELECT count(*) FROM zof_neutral_conversation_metadata")
            ).scalar_one()
            == 1
        )


def test_a_label_already_under_the_new_name_wins(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'both-labels.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    conv = uuid.uuid4().bytes
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _PRE_RENAME_HEAD)
        for key, value in ((_OLD_PROJECT, "old"), ("zof_neutral_project", "new")):
            connection.execute(
                sa.text(
                    "INSERT INTO conversation_labels (workspace_id, conversation_id, key, "
                    "value, updated_at) VALUES (0, :id, :key, :value, 1)"
                ),
                {"id": conv, "key": key, "value": value},
            )
        command.upgrade(config, "head")
        rows = connection.execute(sa.text("SELECT key, value FROM conversation_labels")).all()
        assert [tuple(row) for row in rows] == [("zof_neutral_project", "new")]
