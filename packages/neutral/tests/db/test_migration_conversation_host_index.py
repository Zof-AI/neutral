"""The startup host lookup adds only a reversible index to existing metadata."""

from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests.db._pre_rename import PRE_RENAME_METADATA_TABLE


def test_conversation_host_index_preserves_existing_rows() -> None:
    migration = import_module(
        "zof_neutral.db.migrations.versions.nf12ab34cd56_index_conversations_by_host"
    )
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(
            sa.text(
                f"CREATE TABLE {PRE_RENAME_METADATA_TABLE} "
                "(workspace_id INTEGER, id BLOB, host_id BLOB, PRIMARY KEY (workspace_id, id))"
            )
        )
        connection.execute(
            sa.text(f"INSERT INTO {PRE_RENAME_METADATA_TABLE} VALUES (0, X'01', X'02')")
        )
        migration.upgrade()
        assert sa.inspect(connection).get_table_names() == [PRE_RENAME_METADATA_TABLE]
        indexes = sa.inspect(connection).get_indexes(PRE_RENAME_METADATA_TABLE)
        assert indexes == [
            {
                "name": "ix_conversation_metadata_host_id",
                "column_names": ["workspace_id", "host_id", "id"],
                "unique": 0,
                "dialect_options": {},
            }
        ]
        migration.downgrade()
        assert sa.inspect(connection).get_indexes(PRE_RENAME_METADATA_TABLE) == []
        assert (
            connection.execute(
                sa.text(f"SELECT count(*) FROM {PRE_RENAME_METADATA_TABLE}")
            ).scalar()
            == 1
        )
    engine.dispose()
