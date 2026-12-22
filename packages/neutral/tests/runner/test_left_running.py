"""Programs an agent left running in its sandbox are told apart from the sandbox's own."""

from __future__ import annotations

import psutil
import pytest

from zof_neutral.runner import left_running
from zof_neutral.runner.left_running import Program, has_other_programs

_PYTHON = "/opt/venv/bin/python"
_SANDBOX = [
    Program(1, 0, ("/sbin/docker-init", "--", "bash", "-c", "...")),
    Program(7, 1, ("timeout", "-s", "TERM", "86400", "zof-neutral", "host")),
    Program(8, 7, (_PYTHON, "/opt/venv/bin/zof-neutral", "host", "--server", "http://s")),
    Program(20, 8, (_PYTHON, "-P", "-m", "zof_neutral.runner._entry")),
    Program(21, 20, (_PYTHON, "-P", "-m", "zof_neutral.runtime.harnesses._runner")),
    Program(22, 20, ("bwrap", "--ro-bind", "/", "/", _PYTHON, "-m", "zof_neutral.inner.os_env")),
    Program(23, 22, (_PYTHON, "-P", "-m", "zof_neutral.inner.os_env")),
]
_NATIVE = [
    Program(30, 8, ("tmux", "-S", "/tmp/t", "new-session")),
    Program(31, 30, ("bash", "-c", "claude --resume")),
    Program(32, 31, ("claude", "--resume")),
    Program(33, 20, ("node", "/usr/local/bin/codex", "app-server")),
    Program(34, 33, ("/usr/local/lib/codex/bin/codex", "app-server")),
]


@pytest.mark.parametrize("programs", [_SANDBOX, _SANDBOX + _NATIVE], ids=["plain", "native"])
def test_a_sandboxs_own_programs_do_not_count(programs: list[Program]) -> None:
    assert has_other_programs(programs) is False


@pytest.mark.parametrize(
    "left",
    [
        [Program(40, 8, ("sleep", "600"))],
        [Program(40, 8, ("bash", "migrate.sh")), Program(41, 40, ("sleep", "5"))],
        [Program(40, 8, ("bash", "-c", "while :; do :; done"))],
        [Program(40, 8, ("node", "/app/node_modules/.bin/vite"))],
        [Program(40, 8, (_PYTHON, "manage.py", "migrate"))],
        [Program(40, 8, (_PYTHON, "-m", "http.server"))],
        [Program(40, 21, ("npm", "run", "dev"))],
        [Program(40, 1, ("claude", "-p", "a long job"))],
        # The host is the subreaper, so what outlives its shell lands under it, not under init.
        [Program(40, 8, ("claude", "-p", "a long job"))],
        [Program(40, 8, ("node", "/usr/local/bin/codex", "exec", "a long job"))],
        [
            Program(40, 8, ("bash", "-c", "claude -p job; echo done")),
            Program(41, 40, ("claude", "-p", "job")),
        ],
        [Program(41, 40, ("claude", "-p", "its parent just ended"))],
        [Program(39, 30, ("bash",)), Program(40, 39, ("make", "all"))],
        [Program(40, 8, ())],
    ],
    ids=[
        "nohup",
        "script",
        "busy-shell",
        "dev-server",
        "migration",
        "module",
        "child-of-the-agent",
        "detached-agent",
        "agent-under-the-host",
        "node-agent-under-the-host",
        "agent-in-a-detached-shell",
        "agent-without-a-parent",
        "tmux-job",
        "unreadable",
    ],
)
def test_a_program_left_running_counts(left: list[Program]) -> None:
    assert has_other_programs(_SANDBOX + _NATIVE + left) is True


def test_an_unreadable_process_list_gives_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_attrs: object) -> None:
        raise psutil.AccessDenied()

    monkeypatch.setattr(left_running.psutil, "process_iter", fail)
    assert left_running.other_programs_running() is None


def test_the_real_process_list_can_be_read() -> None:
    # This test's own pytest process is no program of a sandbox's.
    assert left_running.other_programs_running() in (True, None)
