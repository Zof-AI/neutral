"""Tests for the connector catalog migration (revision zc1a2b3c4d5e)."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from zof_neutral.db.utils import _build_alembic_config, clear_engine_cache

_REVISION = "zc1a2b3c4d5e"
_PREVIOUS = "zn1a2b3c4d5e"
_TABLES = {"connectors", "connector_tools", "connector_rules", "connector_events"}
_PRIMARY_KEYS = {
    "connectors": ["workspace_id", "id"],
    "connector_tools": ["workspace_id", "connector_id", "name"],
    "connector_rules": ["workspace_id", "id"],
    "connector_events": ["workspace_id", "id"],
}


def _migrate(engine: sa.Engine, revision: str, *, down: bool = False) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    run = command.downgrade if down else command.upgrade
    if engine.dialect.name != "sqlite":
        # Older migrations use autocommit blocks, which cannot run inside an outer transaction.
        run(config, revision)
        return
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        run(config, revision)


def _check_upgrade_downgrade(engine: sa.Engine) -> None:
    _migrate(engine, _PREVIOUS)
    assert not _TABLES & set(sa.inspect(engine).get_table_names())

    _migrate(engine, _REVISION)
    inspector = sa.inspect(engine)
    assert set(inspector.get_table_names()) >= _TABLES
    for table, columns in _PRIMARY_KEYS.items():
        assert inspector.get_pk_constraint(table)["constrained_columns"] == columns
        assert inspector.get_foreign_keys(table) == []

    _migrate(engine, _PREVIOUS, down=True)
    assert not _TABLES & set(sa.inspect(engine).get_table_names())


def test_migration_upgrade_downgrade(tmp_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'connectors.db'}")
    try:
        _check_upgrade_downgrade(engine)
    finally:
        engine.dispose()
        clear_engine_cache()


def test_rule_column_has_no_value_check(tmp_path: Path) -> None:
    """An unreadable rule must be storable so the resolver can fail closed on it."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'connectors.db'}")
    try:
        _migrate(engine, _REVISION)
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO connector_rules (workspace_id, id, connector_id, tool, scope, "
                    "user_id, rule, set_by, set_at) VALUES "
                    "(0, 1, 'c', 't', 'workspace', NULL, 'garbage', 'u', 1)"
                )
            )
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.fixture()
def postgres_engine() -> Iterator[sa.Engine]:
    root = os.environ.get("ZOF_NEUTRAL_TEST_DB_URI", "")
    url = sa.engine.make_url(root) if root else None
    if url is None or not url.get_backend_name().startswith("postgres"):
        pytest.skip("needs ZOF_NEUTRAL_TEST_DB_URI pointing at Postgres")
    name = f"connector_catalog_{uuid.uuid4().hex[:8]}"
    admin = sa.create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    engine = sa.create_engine(url.set(database=name))
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


def test_migration_upgrade_downgrade_postgres(postgres_engine: sa.Engine) -> None:
    _check_upgrade_downgrade(postgres_engine)
