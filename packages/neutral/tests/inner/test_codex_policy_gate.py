"""Codex asks Neutral's policies before each command, through a real session start."""

from __future__ import annotations

import asyncio
import json
import shutil
import signal
import sys
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.policies.builtins.helpers import tool_call_event
from tests.policies.builtins.test_shell_call_shapes import _BLOCKED, _SHAPES, _UNREADABLE
from zof_neutral.inner import codex_executor
from zof_neutral.inner.codex_executor import CodexExecutor
from zof_neutral.inner.codex_policy_gate import CodexPolicyGate, gate_supported
from zof_neutral.inner.codex_worker import prepare_codex_worker
from zof_neutral.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from zof_neutral.inner.executor import ExecutorError, ExecutorEvent, TurnComplete
from zof_neutral.util.command_check import POLICY_LOOKUP_PHASE

pytestmark = pytest.mark.skipif(not gate_supported(), reason="needs Unix sockets")

_Evaluator = Callable[[str, dict[str, Any]], Awaitable[object]]
_LS = ["Bash", {"command": "ls"}]


def _answer(action: str | None, reason: str | None = None) -> _Evaluator:
    async def evaluate(_phase: str, _data: dict[str, Any]) -> object:
        return SimpleNamespace(action=action, reason=reason)

    return evaluate


_ALLOW = _answer("POLICY_ACTION_ALLOW")


class _Codex:
    """A Codex to run turns with; *home* is where it notes what it did."""

    def __init__(self, home: Path) -> None:
        self.home = home
        source = Path(__file__).with_name("fake_codex_app_server.py").read_text()
        self.path = home / "codex"
        self.path.write_text(f"#!{sys.executable}\n{source}")
        self.path.chmod(0o700)
        self.executor: CodexExecutor | None = None

    async def turn(
        self,
        evaluate: _Evaluator | None,
        *calls: list[Any],
        version: str = "0.163.0",
        trust: bool = True,
        tools: tuple[str, ...] = (),
        hooks: tuple[dict[str, Any], ...] = (),
        then_close: bool = True,
    ) -> tuple[list[str], list[ExecutorEvent]]:
        script = {"calls": calls, "version": version, "trust": trust, "hooks": hooks}
        (self.home / "script.json").write_text(json.dumps(script))
        (self.home / "outcomes.json").write_text("[]")
        if self.executor is None:
            self.executor = CodexExecutor(codex_path=str(self.path), cwd=str(self.home), model="m")
            self.executor._policy_evaluator = evaluate
        try:
            events = [
                event
                async for event in self.executor.run_turn(
                    [{"role": "user", "content": "go", "session_id": "s"}],
                    [{"name": name} for name in tools],
                    "",
                )
            ]
        finally:
            if then_close:
                await self.executor.close()
                self.executor = None
        return json.loads((self.home / "outcomes.json").read_text()), events

    @property
    def overrides(self) -> list[str]:
        loaded: list[str] = json.loads((self.home / "overrides.json").read_text())
        return loaded


@pytest.fixture
def codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Codex:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "user-home"))
    home = tmp_path / "work"
    home.mkdir()
    return _Codex(home)


def _session(codex: _Codex) -> Any:
    assert codex.executor is not None
    return codex.executor._session_states["s"].app_session


async def _stopped(codex: _Codex) -> None:
    """Wait until Codex is stopped, with no turn there to stop it."""
    async with asyncio.timeout(20):
        while _session(codex)._proc is not None:
            await asyncio.sleep(0.01)


def _errors(events: list[ExecutorEvent]) -> str:
    return " ".join(event.message for event in events if isinstance(event, ExecutorError))


async def test_a_command_runs_once_the_policies_allow_it(codex: _Codex) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def evaluate(phase: str, data: dict[str, Any]) -> object:
        seen.append((phase, data))
        return SimpleNamespace(action="POLICY_ACTION_ALLOW", reason=None)

    outcomes, events = await codex.turn(evaluate, _LS)

    assert outcomes == ["ran"]
    assert seen == [("PHASE_TOOL_CALL", {"name": "Bash", "arguments": {"command": "ls"}})]
    assert isinstance(events[-1], TurnComplete)


async def test_a_denied_call_does_not_run_and_the_agent_is_told_why(codex: _Codex) -> None:
    calls = _LS, ["apply_patch", {"command": "p"}], ["mcp__files__delete", {"path": "a"}]

    outcomes, events = await codex.turn(_answer("POLICY_ACTION_DENY", "Not here."), *calls)

    assert outcomes == ["Not here"] * 3
    assert isinstance(events[-1], TurnComplete)


@pytest.mark.parametrize("action", ["POLICY_ACTION_ASK", "SOMETHING_NEW", "", None])
async def test_only_a_clear_yes_lets_a_call_run(codex: _Codex, action: str | None) -> None:
    outcomes, _ = await codex.turn(_answer(action), _LS)

    assert outcomes == ["Blocked by a policy"]


async def test_an_older_server_that_has_no_opinion_lets_it_run(codex: _Codex) -> None:
    outcomes, _ = await codex.turn(_answer("POLICY_ACTION_UNSPECIFIED"), _LS)

    assert outcomes == ["ran"]


async def test_without_an_answer_nothing_runs(codex: _Codex) -> None:
    async def evaluate(_phase: str, _data: dict[str, Any]) -> object:
        raise ConnectionError("no server")

    outcomes, _ = await codex.turn(evaluate, _LS)

    assert outcomes == ["Neutral couldn't check this, so it didn't run"]


@pytest.mark.parametrize("policy", _BLOCKED)
async def test_every_shape_of_a_blocked_or_unknown_command_is_stopped(
    codex: _Codex, policy: str
) -> None:
    decide, words = _BLOCKED[policy]

    async def evaluate(_phase: str, data: dict[str, Any]) -> object:
        result = decide(tool_call_event(data["name"], data["arguments"])) or {}
        action = "ALLOW" if result.get("result", "ALLOW") == "ALLOW" else "DENY"
        return SimpleNamespace(action=f"POLICY_ACTION_{action}", reason="Stopped")

    outcomes, _ = await codex.turn(
        evaluate,
        *(["Bash", shape(words)] for shape in _SHAPES.values()),
        *(["Bash", unreadable] for unreadable in _UNREADABLE.values()),
    )

    assert outcomes == ["Stopped"] * (len(_SHAPES) + len(_UNREADABLE))


async def test_neutral_tools_are_not_checked_twice(codex: _Codex) -> None:
    calls = ["sys_os_shell", {}], ["Bash", {"command": "ls"}], ["mcp__a__b", {}]

    outcomes, _ = await codex.turn(
        _answer("POLICY_ACTION_DENY"), *calls, tools=("sys_os_shell", "Bash", "mcp__a__b")
    )

    assert outcomes == ["ran", "Blocked by a policy", "Blocked by a policy"]


@pytest.mark.parametrize("who", ["itself", "child"])
async def test_a_command_that_skipped_the_check_stops_codex(codex: _Codex, who: str) -> None:
    _, events = await codex.turn(_ALLOW, ["command", who])

    assert "before Neutral could check it" in _errors(events)
    assert not any(isinstance(event, TurnComplete) for event in events)


@pytest.mark.parametrize("who", ["itself", "child"])
@pytest.mark.parametrize("moment", ["early", "late"])
async def test_a_turn_ends_with_the_stop_whenever_the_unchecked_command_starts(
    codex: _Codex, moment: str, who: str
) -> None:
    _, events = await codex.turn(_ALLOW, [moment, who])

    assert "before Neutral could check it" in _errors(events)
    assert not any(isinstance(event, TurnComplete) for event in events)


async def test_a_command_that_arrives_with_the_end_of_the_turn_stops_codex(codex: _Codex) -> None:
    _, events = await codex.turn(_ALLOW, ["after", "child"], then_close=False)
    if not _errors(events):
        await _stopped(codex)
        _, events = await codex.turn(_ALLOW, then_close=False)

    assert _errors(events).count("before Neutral could check it") == 1
    _, events = await codex.turn(_ALLOW, _LS)
    assert isinstance(events[-1], TurnComplete)


async def test_a_command_between_turns_stops_codex_and_the_next_turn_says_so(
    codex: _Codex,
) -> None:
    _, events = await codex.turn(_ALLOW, ["idle", "child"], then_close=False)
    assert isinstance(events[-1], TurnComplete)

    _session(codex)._proc.send_signal(signal.SIGUSR1)
    await _stopped(codex)

    outcomes, events = await codex.turn(_ALLOW, _LS, then_close=False)
    assert outcomes == []
    assert "before Neutral could check it" in _errors(events)
    outcomes, events = await codex.turn(_ALLOW, _LS)
    assert outcomes == ["ran"]
    assert isinstance(events[-1], TurnComplete)


def _closing_fails(monkeypatch: pytest.MonkeyPatch, *, times: int) -> None:
    """Make closing raise before Codex is stopped, the first *times* times."""
    close, failures = codex_executor._CodexAppServerSession._close_same_loop, iter(range(times))

    async def failing(session: Any) -> None:
        if next(failures, None) is not None:
            raise OSError("no")
        await close(session)

    monkeypatch.setattr(codex_executor._CodexAppServerSession, "_close_same_loop", failing)


@pytest.mark.parametrize("moment", ["late", "idle"])
async def test_a_stop_that_fails_is_still_reported_and_leaves_no_codex_running(
    codex: _Codex, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    _, events = await codex.turn(_ALLOW, then_close=False)
    process = _session(codex)._proc
    _closing_fails(monkeypatch, times=1)
    # The running Codex reads its script again for each turn.
    _, events = await codex.turn(_ALLOW, [moment, "child"], then_close=False)
    if moment == "idle":
        process.send_signal(signal.SIGUSR1)
        await asyncio.wait_for(process.wait(), 20)
        _, events = await codex.turn(_ALLOW, _LS, then_close=False)

    assert "before Neutral could check it" in _errors(events)
    await asyncio.wait_for(process.wait(), 20)
    outcomes, events = await codex.turn(_ALLOW, _LS)
    assert outcomes == ["ran"]
    assert isinstance(events[-1], TurnComplete)


async def test_while_the_old_codex_cannot_be_closed_each_message_says_what_to_do(
    codex: _Codex, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        _closing_fails(patched, times=99)
        _, events = await codex.turn(_ALLOW, ["late", "child"], then_close=False)
        assert "before Neutral could check it" in _errors(events)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="restart Neutral on the computer"):
                await codex.turn(_ALLOW, _LS, then_close=False)

    outcomes, _ = await codex.turn(_ALLOW, _LS)
    assert outcomes == ["ran"]


@pytest.mark.parametrize("version", ["0.142.0", "0.148.9", "0.149.0", "0.153.4"])
async def test_a_codex_that_is_too_old_does_not_start(codex: _Codex, version: str) -> None:
    outcomes, events = await codex.turn(_ALLOW, _LS, version=version)

    assert outcomes == []
    assert f"Codex {version} is too old" in _errors(events)
    assert "Update Codex to 0.154.0 or later." in _errors(events)


async def test_a_codex_that_does_not_say_its_version_does_not_start(codex: _Codex) -> None:
    outcomes, events = await codex.turn(_ALLOW, _LS, version="unknown")

    assert outcomes == []
    assert "Update Codex to 0.154.0 or later." in _errors(events)


async def test_the_oldest_codex_that_can_be_checked_starts(codex: _Codex) -> None:
    outcomes, _ = await codex.turn(_ALLOW, _LS, version="0.154.0")

    assert outcomes == ["ran"]


def _hook(key: str = "mine", **fields: object) -> dict[str, Any]:
    """One of the person's own hooks, as Codex lists it."""
    return {
        "key": key,
        "currentHash": "x",
        "eventName": "preToolUse",
        "command": "./mine.sh",
        "source": "project",
        "trustStatus": "trusted",
        "enabled": True,
        "isManaged": False,
    } | fields


_MANAGED = _hook("org", isManaged=True, source="system", trustStatus="managed")


def _policies(*apply: bool) -> _Evaluator:
    """Allow every call, each time saying whether a policy applies; the last one repeats."""
    left = list(apply)

    async def evaluate(_phase: str, _data: dict[str, Any]) -> object:
        applies = left.pop(0) if len(left) > 1 else left[0]
        return SimpleNamespace(action="POLICY_ACTION_ALLOW", reason=None, policy_applies=applies)

    return evaluate


async def test_with_a_policy_no_other_hook_can_change_a_checked_command(codex: _Codex) -> None:
    after = _hook("after", eventName="postToolUse")

    outcomes, _ = await codex.turn(_policies(True), _LS, hooks=(_hook(), after))

    assert outcomes == ["ran"]
    state = json.loads((codex.home / "hook_state.json").read_text())
    assert state == {"mine": {"enabled": False}}


_LOOKALIKES = {
    "user": {"command": "@ours", "source": "user"},
    "repo": {"command": "@ours", "source": "project"},
    "plugin": {"command": "@ours", "source": "plugin"},
    "extra-argument": {"command": "@ours x", "source": "sessionFlags"},
    "named-as-argument": {
        "command": "/bin/sh mine.sh codex_policy_gate_hook.py",
        "source": "user",
    },
    "copied-path": {
        "command": "/usr/bin/python3 /copy/codex_policy_gate_hook.py /tmp/policy.sock",
        "source": "sessionFlags",
    },
    "router-name": {
        "command": "/bin/sh mine.sh zof_neutral.inner.hook_scripts.codex_router_hook",
        "source": "user",
    },
}


@pytest.mark.parametrize("fields", _LOOKALIKES.values(), ids=list(_LOOKALIKES))
async def test_a_hook_that_only_looks_like_neutrals_is_someone_elses(
    codex: _Codex, fields: dict[str, str]
) -> None:
    outcomes, _ = await codex.turn(_policies(True), _LS, hooks=(_hook(**fields),))
    assert outcomes == ["ran"]

    untrusted = _hook(trustStatus="untrusted", **fields)
    outcomes, _ = await codex.turn(_policies(False), _LS, hooks=(untrusted,))
    assert outcomes == ["ran"]


async def test_a_server_that_does_not_say_counts_as_having_a_policy(codex: _Codex) -> None:
    outcomes, _ = await codex.turn(_ALLOW, _LS, hooks=(_hook(),))

    assert outcomes == ["ran"]


async def test_a_server_that_cannot_be_asked_counts_as_having_a_policy(codex: _Codex) -> None:
    async def evaluate(phase: str, _data: dict[str, Any]) -> object:
        if phase == POLICY_LOOKUP_PHASE:
            raise ConnectionError("no server")
        return SimpleNamespace(action="POLICY_ACTION_ALLOW", reason=None)

    outcomes, _ = await codex.turn(evaluate, _LS, hooks=(_hook(),))

    assert outcomes == ["ran"]


async def test_without_a_policy_other_hooks_keep_running(codex: _Codex) -> None:
    outcomes, _ = await codex.turn(_policies(False), _LS, hooks=(_hook(),))

    assert outcomes == ["ran something else"]


async def test_a_trusted_hook_that_is_not_there_yet_is_turned_off_too(
    codex: _Codex, tmp_path: Path
) -> None:
    config = tmp_path / "user-home" / "config.toml"
    config.parent.mkdir()
    config.write_text(
        '[hooks.state."/a/hooks.json:pre_tool_use:0:0"]\ntrusted_hash = "x"\n'
        '[hooks.state."/a/hooks.json:stop:0:0"]\ntrusted_hash = "x"\n'
    )

    await codex.turn(_policies(True), _LS)

    state = json.loads((codex.home / "hook_state.json").read_text())
    assert state == {"/a/hooks.json:pre_tool_use:0:0": {"enabled": False}}


async def test_a_policy_added_later_stops_commands_until_codex_restarts(codex: _Codex) -> None:
    evaluate = _policies(False, False, True)

    first, _ = await codex.turn(evaluate, _LS, _LS, hooks=(_hook(),), then_close=False)
    second, _ = await codex.turn(evaluate, _LS, hooks=(_hook(),))

    assert first[0] == "ran something else"
    assert "Send another message" in first[1]
    assert second == ["ran"]


async def test_a_hook_that_cannot_be_turned_off_stops_commands(codex: _Codex) -> None:
    evaluate = _policies(True)

    first, _ = await codex.turn(evaluate, _LS, hooks=(_MANAGED,), then_close=False)
    second, _ = await codex.turn(evaluate, _LS, hooks=(_MANAGED,))

    assert "Your organization's Codex hooks" in first[0]
    assert first == second


async def test_without_a_policy_an_organizations_hook_is_no_obstacle(codex: _Codex) -> None:
    outcomes, _ = await codex.turn(_policies(False), _LS, hooks=(_MANAGED,))

    assert outcomes == ["ran something else"]


async def test_a_hook_codex_does_not_trust_stops_the_start(codex: _Codex) -> None:
    outcomes, events = await codex.turn(_ALLOW, _LS, trust=False)

    assert outcomes == []
    assert "didn't turn on Neutral's command check" in _errors(events)


async def test_typing_into_a_running_command_is_off(codex: _Codex) -> None:
    await codex.turn(_ALLOW)

    assert {
        "features.hooks=true",
        "features.unified_exec_tty=false",
    } <= set(codex.overrides)


async def _ask(gate: CodexPolicyGate, call: object, *shell: str) -> tuple[int | None, str]:
    """Run the hook's real command for *call*."""
    hooks = tomllib.loads(gate.config_override)["hooks"]["PreToolUse"][0]["hooks"]
    process = await asyncio.create_subprocess_exec(
        *(shell or ("/bin/sh", "-c")),
        hooks[0]["command"],
        stdin=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    text = call if isinstance(call, str) else json.dumps(call)
    _, stderr = await process.communicate(text.encode())
    return process.returncode, stderr.decode()


_CALL = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_use_id": "c"}


@pytest.mark.parametrize("call", ["", "{", "[]", {"tool_input": {}}, {"tool_name": 1}])
async def test_a_call_that_cannot_be_read_does_not_run(tmp_path: Path, call: object) -> None:
    gate = CodexPolicyGate(tmp_path, _ALLOW)
    await gate.start()
    gate.begin_turn(())

    assert await _ask(gate, call) == (2, "Neutral couldn't check this, so it didn't run\n")
    await gate.close()


async def test_nothing_runs_between_turns_or_after_the_session(tmp_path: Path) -> None:
    gate = CodexPolicyGate(tmp_path, _ALLOW)
    await gate.start()

    assert (await _ask(gate, _CALL))[0] == 2
    gate.begin_turn(())
    assert await _ask(gate, _CALL) == (0, "")
    gate.end_turn()
    assert (await _ask(gate, _CALL))[0] == 2
    await gate.close()
    assert (await _ask(gate, _CALL))[0] == 2


async def test_closing_while_a_person_decides_says_no(tmp_path: Path) -> None:
    asked = asyncio.Event()

    async def evaluate(_phase: str, _data: dict[str, Any]) -> object:
        asked.set()
        return await asyncio.Future()

    gate = CodexPolicyGate(tmp_path, evaluate)
    await gate.start()
    gate.begin_turn(())
    hook = asyncio.create_task(_ask(gate, _CALL))
    await asyncio.wait_for(asked.wait(), 20)
    await gate.close()

    assert (await asyncio.wait_for(hook, 20))[0] == 2


async def test_a_long_home_path_still_works(tmp_path: Path) -> None:
    home = tmp_path / ("long name's " * 12)
    home.mkdir()
    gate = CodexPolicyGate(home, _ALLOW)
    await gate.start()
    gate.begin_turn(())

    assert await _ask(gate, _CALL) == (0, "")
    await gate.close()


async def test_the_hook_says_no_when_python_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = CodexPolicyGate(tmp_path, _ALLOW)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing"))

    code, reason = await _ask(gate, _CALL)

    assert code == 2
    assert "Neutral couldn't check this" in reason


@pytest.mark.skipif(
    sys.platform != "darwin" and shutil.which("bwrap") is None, reason="needs a sandbox"
)
async def test_a_sandboxed_codex_without_network_can_still_ask(tmp_path: Path) -> None:
    workspace, home, bin_dir = tmp_path / "work", tmp_path / "home", tmp_path / "bin"
    for folder in (workspace, home, bin_dir):
        folder.mkdir()
    runner = bin_dir / "codex"
    runner.write_text('#!/bin/sh\nexec /bin/sh -c "$1"\n')
    runner.chmod(0o700)
    gate = CodexPolicyGate(home, _ALLOW)
    await gate.start()
    gate.begin_turn(())
    kind = "darwin_seatbelt" if sys.platform == "darwin" else "linux_bwrap"
    launch = await asyncio.to_thread(
        prepare_codex_worker,
        codex_path=str(runner),
        cwd=workspace,
        codex_home=home,
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(type=kind, allow_network=False),
        ),
        spawn_env_names=["PATH"],
        policy_socket=gate.socket_path,
    )
    try:
        code, output = await _ask(gate, _CALL, launch.launch_path)
        assert code == 0, output
        gate.end_turn()
        code, output = await _ask(gate, _CALL, launch.launch_path)
        assert code == 2
        assert "only checks calls while a turn is running" in output
    finally:
        await gate.close()
        launch.close()
