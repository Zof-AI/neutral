"""Whether a sandbox runs anything beyond its own programs, such as a job its agent left behind.

A pause stops every process, so the server asks before it takes an idle sandbox's place. Only
the answer leaves this module: no names, pids or command lines.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from pathlib import PurePath
from typing import NamedTuple

import psutil  # type: ignore[import-untyped]

# They only start or hold other programs, so they count as what they hold.
_WRAPPERS = frozenset({"bash", "sh", "dash", "zsh", "bwrap", "timeout"})
_INTERPRETERS = ("python", "node")


class Program(NamedTuple):
    pid: int
    parent: int
    argv: tuple[str, ...]


def _names(argv: tuple[str, ...]) -> set[str]:
    """The program's name, and its script's when an interpreter runs one."""
    names = {PurePath(argv[0]).name}
    if PurePath(argv[0]).name.startswith(_INTERPRETERS):
        script = next((arg for arg in argv[1:] if not arg.startswith("-")), "")
        names.add(PurePath(script).name)
    return names


def _is_neutral(argv: tuple[str, ...]) -> bool:
    if "zof-neutral" in _names(argv):
        return True
    if not PurePath(argv[0]).name.startswith("python") or "-m" not in argv[:-1]:
        return False
    module = argv[argv.index("-m") + 1]
    return module.split(".")[0] == "zof_neutral"


def has_other_programs(programs: Iterable[Program]) -> bool:
    """Whether *programs*, all those in a sandbox, include one that is not the sandbox's own.

    Its own are Docker's init, Neutral, tmux and the agent CLIs Neutral started. Anything else
    counts, an MCP server too, since nothing tells it from a job.
    """
    from zof_neutral.onboarding.harness_install import harness_binaries

    agents = harness_binaries()
    listed = list(programs)
    children: dict[int, list[Program]] = defaultdict(list)
    for program in listed:
        children[program.parent].append(program)

    def own(program: Program) -> bool:
        if program.pid == 1:
            return True
        if not program.argv:
            return False
        names = _names(program.argv)
        if _is_neutral(program.argv) or program.argv[0].split(":")[0].endswith("tmux"):
            return True
        if names & _WRAPPERS:
            return bool(children[program.pid])
        # An agent CLI whose starter is gone was detached to work on its own.
        return program.parent != 1 and bool(names & agents)

    return not all(own(program) for program in listed)


def other_programs_running() -> bool | None:
    """:func:`has_other_programs` for this machine, or ``None`` when it can't be read."""
    try:
        found = [
            Program(p.info["pid"], p.info["ppid"] or 0, tuple(p.info["cmdline"] or ()))
            for p in psutil.process_iter(["pid", "ppid", "cmdline", "status"])
            if p.info["status"] != psutil.STATUS_ZOMBIE
        ]
    except (psutil.Error, OSError):
        return None
    return has_other_programs(found) if found else None
