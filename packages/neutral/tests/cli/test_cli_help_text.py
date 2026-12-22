from __future__ import annotations

from collections.abc import Iterator

import click
import pytest

from zof_neutral.cli import cli

_DOCSTRING_MARKUP = (":param ", ":returns:", ":raises ", "``")


def _commands(
    group: click.Group, path: tuple[str, ...] = ()
) -> Iterator[tuple[str, click.Command]]:
    for name, command in sorted(group.commands.items()):
        yield " ".join((*path, name)), command
        if isinstance(command, click.Group):
            yield from _commands(command, (*path, name))


@pytest.mark.parametrize(("path", "command"), list(_commands(cli)), ids=lambda value: str(value))
def test_help_shows_no_docstring_markup(path: str, command: click.Command) -> None:
    help_text = click.Context(command, info_name=path).get_help()
    leaked = [marker for marker in _DOCSTRING_MARKUP if marker in help_text]
    assert not leaked, f"`{path} --help` shows docstring markup {leaked}"
