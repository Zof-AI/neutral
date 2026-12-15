"""Names that applied migrations created before the Zof Neutral rename (``zn1a2b3c4d5e``)."""

from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa

# Spelled in pieces so the rename script leaves it alone.
PRE_RENAME_PREFIX = "om" + "nigent"
PRE_RENAME_METADATA_TABLE = f"{PRE_RENAME_PREFIX}_conversation_metadata"
POST_RENAME_TABLE = "zof_neutral_conversation_metadata"


def metadata_table_in(bind: sa.engine.Connection | sa.engine.Engine) -> str:
    """The metadata table's name in *bind*'s schema, before or after the rename."""
    names = set(sa.inspect(bind).get_table_names())
    return PRE_RENAME_METADATA_TABLE if PRE_RENAME_METADATA_TABLE in names else POST_RENAME_TABLE


@contextmanager
def pre_rename_table(connection: sa.engine.Connection) -> Iterator[None]:
    """Give a pre-rename migration's own functions the table name it was written for."""
    renamed = POST_RENAME_TABLE in sa.inspect(connection).get_table_names()
    if renamed:
        connection.execute(
            sa.text(f"ALTER TABLE {POST_RENAME_TABLE} RENAME TO {PRE_RENAME_METADATA_TABLE}")
        )
    try:
        yield
    finally:
        if renamed:
            connection.execute(
                sa.text(f"ALTER TABLE {PRE_RENAME_METADATA_TABLE} RENAME TO {POST_RENAME_TABLE}")
            )
