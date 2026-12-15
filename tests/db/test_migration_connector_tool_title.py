"""The connector tool title column (revision zd1a2b3c4d5e) keeps existing rows."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from zof_neutral.db.utils import _build_alembic_config, clear_engine_cache


def test_title_is_added_and_removed_without_losing_tools(tmp_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'titles.db'}")
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))

    def step(move: object, revision: str) -> list[str]:
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            move(config, revision)  # type: ignore[operator]  # alembic's untyped commands
        return [c["name"] for c in sa.inspect(engine).get_columns("connector_tools")]

    try:
        assert "title" not in step(command.upgrade, "zc1a2b3c4d5e")
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO connector_tools (workspace_id, connector_id, name, schema_sha256,"
                " first_seen_at, needs_review, removed)"
                " VALUES (0, 'notes', 'search', 'a', 1, 0, 0)"
            )
        assert "title" in step(command.upgrade, "zd1a2b3c4d5e")
        with engine.begin() as conn:
            assert conn.exec_driver_sql("SELECT name, title FROM connector_tools").all() == [
                ("search", None)
            ]
        assert "title" not in step(command.downgrade, "zc1a2b3c4d5e")
        with engine.begin() as conn:
            assert conn.exec_driver_sql("SELECT name FROM connector_tools").all() == [("search",)]
    finally:
        engine.dispose()
        clear_engine_cache()
