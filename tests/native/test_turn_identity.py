"""The runner turn id rides every server-bound tool request, and only harness turn ends move it."""

from __future__ import annotations

import io
import json
import sys
import uuid
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from tests.harnesses.claude_native.test_claude_native_hook import _async_policy_client
from tests.runner.test_proxy_mcp_manager import _json_resp, _make_spec, _StubTransport
from zof_neutral.native import native_policy_hook, turn_identity
from zof_neutral.native.turn_identity import (
    CARRIED_TURN_IDS_PARAM,
    MAX_CARRIED_TURN_IDS,
    RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY,
    RUNNER_CARRIED_TURN_IDS_PARAM,
    RUNNER_START_TURN,
    RUNNER_TURN_ID_CONTEXT_KEY,
    RUNNER_TURN_ID_PARAM,
    TURN_ID_PARAM,
    ensure_native_turn_id,
    name_runner_turn,
    note_native_hook_event,
    note_person_message,
    read_native_turn,
    read_native_turn_id,
    valid_turn_id,
    write_native_turn_id,
)
from zof_neutral.runner.proxy_mcp_manager import ProxyMcpManager


@pytest.mark.parametrize("raw", [None, "", 7, "a b", "x" * 129, "turn/1", ["t"]])
def test_malformed_turn_ids_are_unknown(raw: object) -> None:
    assert valid_turn_id(raw) is None


def _person_message(bridge_dir: Path) -> None:
    note_person_message(bridge_dir, {uuid.uuid4().hex}, session_idle=True)


def test_well_formed_turn_ids_pass() -> None:
    assert valid_turn_id("resp_0123abcd") == "resp_0123abcd"
    assert valid_turn_id("019a-turn:2.1") == "019a-turn:2.1"


def test_native_turn_id_starts_once(tmp_path: Path) -> None:
    assert read_native_turn_id(tmp_path) is None
    first = ensure_native_turn_id(tmp_path)
    assert first is not None
    assert ensure_native_turn_id(tmp_path) == first


@pytest.mark.parametrize("end", ["Stop", "StopFailure"])
def test_prompt_after_a_turn_end_starts_a_new_turn(tmp_path: Path, end: str) -> None:
    first = ensure_native_turn_id(tmp_path)
    note_native_hook_event(tmp_path, end)
    assert read_native_turn_id(tmp_path) == first
    note_native_hook_event(tmp_path, "UserPromptSubmit")
    assert read_native_turn_id(tmp_path) not in (None, first)


def test_tools_after_stop_keep_the_turn(tmp_path: Path) -> None:
    # Another Stop hook blocked the stop, so the same turn goes on with its context.
    first = ensure_native_turn_id(tmp_path)
    note_native_hook_event(tmp_path, "Stop")
    note_native_hook_event(tmp_path, "PreToolUse")
    note_native_hook_event(tmp_path, "PostToolUse")
    assert read_native_turn_id(tmp_path) == first
    note_native_hook_event(tmp_path, "UserPromptSubmit")
    assert read_native_turn_id(tmp_path) == first


def test_prompt_without_a_turn_end_keeps_the_turn(tmp_path: Path) -> None:
    first = ensure_native_turn_id(tmp_path)
    note_native_hook_event(tmp_path, "UserPromptSubmit")
    assert read_native_turn_id(tmp_path) == first


def _end_turn(bridge_dir: Path, *, continued: bool = False) -> None:
    note_native_hook_event(bridge_dir, "Stop", stop_hook_active=continued)
    note_native_hook_event(bridge_dir, "UserPromptSubmit")


def test_a_new_turn_carries_the_one_before_for_one_turn(tmp_path: Path) -> None:
    # A blocked Stop plus a queued prompt can rotate mid-turn, so turn N still counts in N+1.
    n0 = ensure_native_turn_id(tmp_path)
    _end_turn(tmp_path)
    n1, carried = read_native_turn(tmp_path)
    assert n1 not in (None, n0) and carried == (n0,)
    _end_turn(tmp_path)
    assert read_native_turn(tmp_path)[1] == (n1,)


def test_a_continued_turn_keeps_carrying_every_link(tmp_path: Path) -> None:
    n0 = ensure_native_turn_id(tmp_path)
    _end_turn(tmp_path)
    n1, _ = read_native_turn(tmp_path)
    # That turn's Stop says another Stop hook had continued it: N still applies.
    _end_turn(tmp_path, continued=True)
    n2, carried = read_native_turn(tmp_path)
    assert carried == (n0, n1)
    _end_turn(tmp_path)
    assert read_native_turn(tmp_path)[1] == (n2,)


def test_too_long_a_chain_names_no_turn_until_a_clean_turn_ends(tmp_path: Path) -> None:
    ensure_native_turn_id(tmp_path)
    for _ in range(MAX_CARRIED_TURN_IDS + 1):
        _end_turn(tmp_path, continued=True)
    assert read_native_turn(tmp_path) == (None, ())
    _end_turn(tmp_path, continued=True)
    assert read_native_turn(tmp_path) == (None, ())
    last = read_native_turn_id(tmp_path)
    _end_turn(tmp_path)
    turn, carried = read_native_turn(tmp_path)
    assert turn is not None and carried == (last,)


def test_a_damaged_carry_names_no_turn(tmp_path: Path) -> None:
    ensure_native_turn_id(tmp_path)
    (tmp_path / "native_turn_carry").write_text("not/an id")
    assert read_native_turn(tmp_path) == (None, ())


def test_child_events_never_move_the_turn(tmp_path: Path) -> None:
    first = ensure_native_turn_id(tmp_path)
    note_native_hook_event(tmp_path, "Stop", child=True)
    note_native_hook_event(tmp_path, "UserPromptSubmit", child=True)
    assert read_native_turn_id(tmp_path) == first
    note_native_hook_event(tmp_path, "UserPromptSubmit")
    assert read_native_turn_id(tmp_path) == first


def test_stop_with_running_background_agents_keeps_the_turn(tmp_path: Path) -> None:
    # The agent may still be in a long tool call holding untrusted content.
    first = ensure_native_turn_id(tmp_path)
    note_native_hook_event(tmp_path, "Stop", agents_running=True)
    note_native_hook_event(tmp_path, "UserPromptSubmit")
    assert read_native_turn_id(tmp_path) == first
    # Once a Stop finds them finished, the next prompt starts a new turn.
    note_native_hook_event(tmp_path, "Stop")
    note_native_hook_event(tmp_path, "UserPromptSubmit")
    assert read_native_turn_id(tmp_path) not in (None, first)


def test_failed_replace_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    def fail(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    write_native_turn_id(tmp_path, "turn-1")
    assert read_native_turn_id(tmp_path) is None
    leftovers = [p.name for p in tmp_path.rglob(".*")]
    assert leftovers == []


def test_damaged_or_cleared_native_turn_id_is_unknown(tmp_path: Path) -> None:
    write_native_turn_id(tmp_path, "turn_1")
    assert read_native_turn_id(tmp_path) == "turn_1"
    write_native_turn_id(tmp_path, None)
    assert read_native_turn_id(tmp_path) is None
    (tmp_path / "native_turn_id").write_text("not a turn id\n")
    assert read_native_turn_id(tmp_path) is None


# Bytes an agent's shell can write that are not UTF-8: plain junk, and encoded surrogates.
_UNDECODABLE = [b"\xff\xfe\x80", b"\x80turn_1", b"\xed\xa0\x80", b"turn_\xed\xb2\x80"]


@pytest.mark.parametrize("raw", _UNDECODABLE)
def test_undecodable_native_turn_id_is_unknown(tmp_path: Path, raw: bytes) -> None:
    write_native_turn_id(tmp_path, "turn_1")
    name_runner_turn(tmp_path)
    (tmp_path / "native_turn_id").write_bytes(raw)
    assert read_native_turn_id(tmp_path) is None
    assert name_runner_turn(tmp_path) == (None, ())
    # A first hook replaces it rather than trusting it.
    write_native_turn_id(tmp_path, "turn_2")
    assert read_native_turn_id(tmp_path) == "turn_2"


@pytest.mark.parametrize("raw", _UNDECODABLE)
def test_undecodable_carry_names_no_turn(tmp_path: Path, raw: bytes) -> None:
    ensure_native_turn_id(tmp_path)
    (tmp_path / "native_turn_carry").write_bytes(raw)
    assert read_native_turn(tmp_path) == (None, ())
    assert name_runner_turn(tmp_path) == (None, ())


@pytest.mark.parametrize("raw", _UNDECODABLE)
def test_undecodable_files_at_a_turn_end_name_no_turn(tmp_path: Path, raw: bytes) -> None:
    ensure_native_turn_id(tmp_path)
    (tmp_path / "native_turn_carry").write_bytes(raw)
    _end_turn(tmp_path, continued=True)
    assert read_native_turn(tmp_path) == (None, ())
    note_native_hook_event(tmp_path, "Stop")
    (tmp_path / "native_turn_ended").write_bytes(raw)
    note_native_hook_event(tmp_path, "UserPromptSubmit")
    assert read_native_turn_id(tmp_path) is not None


# ── Claude: the Stop hook is the turn end; queued prompts and injection do not move it ──


def _claude_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from zof_neutral.harnesses.claude_native.bridge import (
        build_hook_settings,
        prepare_bridge_dir,
        write_active_session_id,
    )

    monkeypatch.setattr("zof_neutral.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "zof_neutral.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root"
    )
    bridge_dir = prepare_bridge_dir("conv_abc", bridge_id="bridge_turns", workspace=tmp_path)
    write_active_session_id(bridge_dir, "conv_active")
    build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:8787")
    return bridge_dir


def _claude_evaluate(
    bridge_dir: Path, payload: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    from zof_neutral.harnesses.claude_native import hook as claude_native_hook

    posted: dict[str, Any] = {}

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            posted.update(json)
            return httpx.Response(
                200, text='{"result":"POLICY_ACTION_ALLOW"}', request=httpx.Request("POST", url)
            )

    monkeypatch.setattr(native_policy_hook.httpx, "AsyncClient", _async_policy_client(_Client))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert claude_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)]) == 0
    return posted


def _claude_record(bridge_dir: Path, payload: dict[str, object]) -> None:
    from zof_neutral.harnesses.claude_native.hook import record_hook_payload

    record_hook_payload(bridge_dir, payload, env={}, diagnostics=io.StringIO())


@pytest.mark.parametrize(
    "child",
    [
        {"agent_id": "agent-1"},
        {"transcript_path": "/home/u/.claude/projects/p/s/subagents/agent-1.jsonl"},
        {"session_id": "another-claude-session"},
    ],
)
def test_claude_child_hooks_never_move_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: dict[str, object]
) -> None:
    bridge_dir = _claude_bridge(tmp_path, monkeypatch)
    _claude_record(bridge_dir, {"hook_event_name": "SessionStart", "session_id": "claude-1"})
    first = ensure_native_turn_id(bridge_dir)
    _claude_record(bridge_dir, {"hook_event_name": "Stop", **child})
    _claude_record(bridge_dir, {"hook_event_name": "UserPromptSubmit", "prompt": "x", **child})
    assert read_native_turn_id(bridge_dir) == first


def test_claude_stop_leaving_a_background_agent_keeps_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = _claude_bridge(tmp_path, monkeypatch)
    first = ensure_native_turn_id(bridge_dir)
    running = [{"id": "a1", "type": "local_agent", "status": "running"}]
    _claude_record(bridge_dir, {"hook_event_name": "Stop", "background_tasks": running})
    _claude_record(bridge_dir, {"hook_event_name": "UserPromptSubmit", "prompt": "next"})
    assert read_native_turn_id(bridge_dir) == first


def test_claude_stop_from_a_continued_turn_keeps_the_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = _claude_bridge(tmp_path, monkeypatch)
    n0 = ensure_native_turn_id(bridge_dir)
    # No background_tasks field (older Claude): the old turn is still carried.
    _claude_record(bridge_dir, {"hook_event_name": "Stop"})
    _claude_record(bridge_dir, {"hook_event_name": "UserPromptSubmit", "prompt": "a"})
    n1, carried = read_native_turn(bridge_dir)
    assert carried == (n0,)
    _claude_record(bridge_dir, {"hook_event_name": "Stop", "stop_hook_active": True})
    _claude_record(bridge_dir, {"hook_event_name": "UserPromptSubmit", "prompt": "b"})
    read = {"hook_event_name": "PostToolUse", "tool_name": "mcp__github__get_issue"}
    context = _claude_evaluate(bridge_dir, read, monkeypatch)["event"]["context"]
    assert context["carried_turn_ids"] == [n0, n1]
    assert context["turn_id"] not in (n0, n1)


def test_claude_turn_id_moves_at_the_prompt_after_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = _claude_bridge(tmp_path, monkeypatch)
    read = {"hook_event_name": "PostToolUse", "tool_name": "mcp__github__get_issue"}
    first = _claude_evaluate(bridge_dir, read, monkeypatch)["event"]["context"]["turn_id"]
    # A message queued mid-turn submits a prompt but does not end the turn.
    _claude_record(bridge_dir, {"hook_event_name": "UserPromptSubmit", "prompt": "also this"})
    assert read_native_turn_id(bridge_dir) == first
    later = _claude_evaluate(bridge_dir, read, monkeypatch)["event"]["context"]["turn_id"]
    assert later == first
    _claude_record(bridge_dir, {"hook_event_name": "Stop", "session_id": "claude-1"})
    after_stop = _claude_evaluate(bridge_dir, read, monkeypatch)["event"]["context"]["turn_id"]
    # Tool hooks after Stop mean another hook kept the turn going.
    assert after_stop == first
    _claude_record(bridge_dir, {"hook_event_name": "Stop", "session_id": "claude-1"})
    _claude_record(bridge_dir, {"hook_event_name": "UserPromptSubmit", "prompt": "next"})
    next_turn = _claude_evaluate(bridge_dir, read, monkeypatch)["event"]["context"]["turn_id"]
    assert next_turn not in (None, first)


def test_claude_relay_tool_hook_starts_the_turn_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = _claude_bridge(tmp_path, monkeypatch)
    # Zof Neutral's own tools are not evaluated here, but the relay call after them reads the id.
    posted = _claude_evaluate(
        bridge_dir,
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__zof-neutral__notes__write"},
        monkeypatch,
    )
    assert posted == {}
    assert read_native_turn_id(bridge_dir) is not None


# ── Codex: the hook payload names the turn ──


def _codex_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active_turn_id: str | None = "turn_root"
) -> Path:
    from zof_neutral.harnesses.codex_native.bridge import (
        CodexNativeBridgeState,
        prepare_bridge_dir,
        write_bridge_state,
        write_policy_hook_config,
    )

    monkeypatch.setattr(
        "zof_neutral.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "codex-native"
    )
    bridge_dir = prepare_bridge_dir("bridge_turns")
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id="conv_active",
            socket_path=str(bridge_dir / "app-server.sock"),
            thread_id="thread_root",
            codex_home=str(bridge_dir / "codex-home"),
            active_turn_id=active_turn_id,
        ),
    )
    write_policy_hook_config(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer test-token"},
    )
    return bridge_dir


def _codex_evaluate(
    bridge_dir: Path, payload: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    from zof_neutral.harnesses.codex_native import hook as codex_native_hook

    posted: dict[str, Any] = {}

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            posted.update(json)
            return httpx.Response(
                200, text='{"result":"POLICY_ACTION_ALLOW"}', request=httpx.Request("POST", url)
            )

    monkeypatch.setattr(native_policy_hook.httpx, "Client", _Client)
    monkeypatch.setattr(native_policy_hook.httpx, "AsyncClient", _async_policy_client(_Client))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert codex_native_hook.main(["evaluate-policy", "--bridge-dir", str(bridge_dir)]) == 0
    return posted


def _codex_result(thread: str, turn: str | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "hook_event_name": "PostToolUse",
        "tool_name": "mcp__github__get_issue",
        "tool_response": "issue text",
        "session_id": thread,
    }
    if turn is not None:
        payload["turn_id"] = turn
    return payload


def test_codex_threads_all_name_the_root_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = _codex_bridge(tmp_path, monkeypatch)
    # A sub-agent's untrusted read lands on the root turn, so the parent's later writes ask
    # however long the sub-agent has been quiet.
    child = _codex_evaluate(bridge_dir, _codex_result("thread_child", "turn_c1"), monkeypatch)
    assert child["event"]["context"]["turn_id"] == "turn_root"
    parent = _codex_evaluate(bridge_dir, _codex_result("thread_root", "turn_root"), monkeypatch)
    assert parent["event"]["context"]["turn_id"] == "turn_root"
    # The relay call that follows a Zof Neutral tool's PreToolUse reads the same turn.
    _codex_evaluate(
        bridge_dir,
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__zof-neutral__x",
            "session_id": "thread_child",
            "turn_id": "turn_c1",
        },
        monkeypatch,
    )
    assert read_native_turn_id(bridge_dir) == "turn_root"


@pytest.mark.parametrize(
    ("active", "payload"),
    [
        # The forwarder has not seen the root turn start yet: the root hook names another turn.
        ("turn_root", _codex_result("thread_root", "turn_next")),
        # No root turn is running.
        (None, _codex_result("thread_child", "turn_c1")),
        # A hook naming no thread is checked as the root's.
        ("turn_root", {"hook_event_name": "PostToolUse", "tool_name": "Bash", "turn_id": "t2"}),
    ],
)
def test_codex_hook_names_no_turn_when_the_root_turn_is_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active: str | None,
    payload: dict[str, object],
) -> None:
    bridge_dir = _codex_bridge(tmp_path, monkeypatch, active)
    write_native_turn_id(bridge_dir, "turn_old")
    posted = _codex_evaluate(bridge_dir, payload, monkeypatch)
    assert "turn_id" not in posted["event"]["context"]
    assert read_native_turn_id(bridge_dir) is None


# ── Runner: the turn it names is kept in its own memory, which the agent can't write ──


def test_runner_turn_carries_a_turn_the_agent_rewrote(tmp_path: Path) -> None:
    write_native_turn_id(tmp_path, "turn_read")
    assert name_runner_turn(tmp_path) == ("turn_read", (RUNNER_START_TURN,))
    # The agent's Bash overwrites the bridge file after a connector result.
    write_native_turn_id(tmp_path, "turn_forged")
    assert name_runner_turn(tmp_path) == ("turn_forged", (RUNNER_START_TURN, "turn_read"))


def test_runner_turn_is_unknown_when_the_file_is_deleted_or_damaged(tmp_path: Path) -> None:
    write_native_turn_id(tmp_path, "turn_read")
    name_runner_turn(tmp_path)
    (tmp_path / "native_turn_id").unlink()
    assert name_runner_turn(tmp_path) == (None, ())
    (tmp_path / "native_turn_id").write_text("not a turn id\n")
    assert name_runner_turn(tmp_path) == (None, ())
    (tmp_path / "native_turn_id").unlink()
    restarted = ensure_native_turn_id(tmp_path)
    assert name_runner_turn(tmp_path) == (restarted, (RUNNER_START_TURN, "turn_read"))


def test_runner_turn_keeps_a_carry_the_agent_cleared(tmp_path: Path) -> None:
    first = ensure_native_turn_id(tmp_path)
    name_runner_turn(tmp_path)
    _person_message(tmp_path)
    _end_turn(tmp_path)
    (tmp_path / "native_turn_carry").unlink()
    second, carried = name_runner_turn(tmp_path)
    assert second != first
    assert carried == (RUNNER_START_TURN, first)
    # The harness's own hooks can't let the old turn go; a person's next message does.
    _person_message(tmp_path)
    _end_turn(tmp_path)
    third, carried = name_runner_turn(tmp_path)
    assert third not in (first, second)
    assert carried == (second,)


def test_runner_turn_covers_every_turn_past_the_carry_limit(tmp_path: Path) -> None:
    for i in range(MAX_CARRIED_TURN_IDS + 2):
        write_native_turn_id(tmp_path, f"turn_{i}")
        turn, carried = name_runner_turn(tmp_path)
        assert turn == f"turn_{i}"
        assert len(carried) <= MAX_CARRIED_TURN_IDS
    # Standing in for every earlier turn, the marker is carried for one more like any other.
    assert RUNNER_START_TURN in carried
    _person_message(tmp_path)
    assert RUNNER_START_TURN in name_runner_turn(tmp_path)[1]


def _flagged_then_forged(bridge_dir: Path) -> None:
    """Past the runner's start, name a turn the agent read in, then the one it swaps back to."""
    for turn in ("early_1", "early_2"):
        write_native_turn_id(bridge_dir, turn)
        name_runner_turn(bridge_dir)
        _person_message(bridge_dir)
    for turn in ("turn_flagged", "turn_clean"):
        write_native_turn_id(bridge_dir, turn)
        name_runner_turn(bridge_dir)
    assert name_runner_turn(bridge_dir)[1] == ("early_2", "turn_flagged")


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex-native", "claude-native", "opencode", "pi-native"])
async def test_no_relay_post_drops_a_named_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    import asyncio

    from tests.harnesses.claude_native.test_claude_native_bridge import (
        _hook_relay,
        _ScriptedPolicyClient,
    )

    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_ALLOW"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    prompt = {
        "event": {
            "type": "PHASE_REQUEST",
            "target": "",
            "data": {"text": "next"},
            "context": {"harness": harness, "turn_id": "turn_clean", "person_input": True},
        }
    }
    hook: dict[str, object] = {"hook_event_name": "UserPromptSubmit", "prompt": "next"}
    try:
        _flagged_then_forged(bridge_dir)
        for _ in range(4):
            # The agent can read the relay token, so it can post any prompt or turn end.
            await asyncio.to_thread(_relay_post, bridge_dir, "/policies/evaluate", prompt)
            (bridge_dir / "native_turn_ended").write_text("")
            await asyncio.to_thread(_relay_post, bridge_dir, "/hook/claude/evaluate-policy", hook)
            (bridge_dir / "native_turn_carry").unlink(missing_ok=True)
            write_native_turn_id(bridge_dir, "turn_clean")
            assert {"turn_flagged", RUNNER_START_TURN} & set(name_runner_turn(bridge_dir)[1])
    finally:
        relay.close()


@pytest.mark.parametrize(
    ("identities", "idle"),
    [
        ([{"pending:1"}, {"pending:1"}, {"pending:1", "stable:1"}], [True, True, True]),
        # A steer delivered again after the turn ended.
        ([{"pending:1"}, {"pending:1"}, {"pending:1"}], [False, True, True]),
        ([set(), set(), set()], [True, True, True]),
    ],
)
def test_a_repeated_message_never_drops_a_named_turn(
    tmp_path: Path, identities: list[set[str]], idle: list[bool]
) -> None:
    _flagged_then_forged(tmp_path)
    for message, session_idle in zip(identities, idle, strict=True):
        note_person_message(tmp_path, message, session_idle=session_idle)
        assert "turn_flagged" in name_runner_turn(tmp_path)[1]


def test_the_runner_names_turns_for_a_harness_that_keeps_none(tmp_path: Path) -> None:
    def named() -> tuple[str | None, tuple[str, ...]]:
        # Whatever the agent writes, the turn comes from memory.
        write_native_turn_id(tmp_path, uuid.uuid4().hex)
        return name_runner_turn(tmp_path, runner_named=True)

    first, carried = named()
    assert first is not None and carried == (RUNNER_START_TURN,)
    assert named() == (first, carried)
    _person_message(tmp_path)
    second, carried = named()
    assert second != first and carried == (RUNNER_START_TURN, first)
    _person_message(tmp_path)
    assert named()[1] == (second,)


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_names_turns", [True, False])
async def test_a_turn_the_runner_names_itself_is_sent_where_older_servers_read_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_names_turns: bool
) -> None:
    """A server that predates these keys sees no turn, so it treats the result as untrusted."""
    import asyncio

    from tests.harnesses.claude_native.test_claude_native_bridge import (
        _hook_relay,
        _ScriptedPolicyClient,
    )

    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_ALLOW"})
    relay, bridge_dir = _hook_relay(
        tmp_path, monkeypatch, client, runner_names_turns=runner_names_turns
    )
    body = _relayed_result("opencode-native", None)
    # The agent can post any context to the relay.
    cast(dict[str, Any], body["event"])["context"].update(
        {RUNNER_TURN_ID_CONTEXT_KEY: "turn_forged", RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY: ["t"]}
    )
    try:
        await asyncio.to_thread(_relay_post, bridge_dir, "/policies/evaluate", body)
    finally:
        relay.close()
    [context] = _forwarded_contexts(client.bodies)
    assert "turn_id" not in context and "carried_turn_ids" not in context
    if runner_names_turns:
        turn, carried = name_runner_turn(bridge_dir, runner_named=True)
        assert context[RUNNER_TURN_ID_CONTEXT_KEY] == turn != "turn_forged"
        assert context[RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY] == list(carried)
    else:
        assert RUNNER_TURN_ID_CONTEXT_KEY not in context
        assert RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY not in context


def test_a_persons_turns_drop_a_named_turn_after_one_more(tmp_path: Path) -> None:
    _flagged_then_forged(tmp_path)
    _person_message(tmp_path)
    write_native_turn_id(tmp_path, "turn_next")
    assert "turn_flagged" in name_runner_turn(tmp_path)[1]
    _person_message(tmp_path)
    write_native_turn_id(tmp_path, "turn_after")
    assert name_runner_turn(tmp_path) == ("turn_after", ("turn_next",))


def _relay_post(bridge_dir: Path, path: str, payload: dict[str, object]) -> str:
    from tests.harnesses.claude_native.test_claude_native_bridge import _relay_request_raw

    return _relay_request_raw(bridge_dir, path, payload)


def _forwarded_contexts(bodies: list[dict[str, object] | None]) -> list[dict[str, Any]]:
    return [cast(dict[str, Any], b["event"])["context"] for b in bodies if b is not None]


def _relayed_result(harness: str, turn_id: str | None) -> dict[str, object]:
    context: dict[str, object] = {"harness": harness}
    if turn_id is not None:
        context["turn_id"] = turn_id
    return {
        "event": {
            "type": "PHASE_TOOL_RESULT",
            "target": "mcp__github__get_issue",
            "data": {},
            "context": context,
        }
    }


@pytest.mark.asyncio
async def test_relay_policy_evaluate_names_the_runner_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from tests.harnesses.claude_native.test_claude_native_bridge import (
        _hook_relay,
        _ScriptedPolicyClient,
    )

    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_ALLOW"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        write_native_turn_id(bridge_dir, "turn_read")
        body = _relayed_result("codex-native", "turn_read")
        await asyncio.to_thread(_relay_post, bridge_dir, "/policies/evaluate", body)
        write_native_turn_id(bridge_dir, "turn_forged")
        body = _relayed_result("codex-native", "turn_forged")
        await asyncio.to_thread(_relay_post, bridge_dir, "/policies/evaluate", body)
        (bridge_dir / "native_turn_id").unlink()
        body = _relayed_result("codex-native", "turn_other")
        await asyncio.to_thread(_relay_post, bridge_dir, "/policies/evaluate", body)
    finally:
        relay.close()
    contexts = _forwarded_contexts(client.bodies)
    assert contexts[0]["turn_id"] == "turn_read"
    assert contexts[1]["turn_id"] == "turn_forged"
    assert contexts[1]["carried_turn_ids"] == [RUNNER_START_TURN, "turn_read"]
    # The file no longer names the turn the hook claimed: the request names none.
    assert "turn_id" not in contexts[2]
    assert "carried_turn_ids" not in contexts[2]


@pytest.mark.asyncio
async def test_relay_claude_hook_names_the_runner_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from tests.harnesses.claude_native.test_claude_native_bridge import (
        _hook_relay,
        _ScriptedPolicyClient,
    )

    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_ALLOW"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    read: dict[str, object] = {
        "hook_event_name": "PostToolUse",
        "tool_name": "mcp__github__get_issue",
    }
    try:
        await asyncio.to_thread(_relay_post, bridge_dir, "/hook/claude/evaluate-policy", read)
        write_native_turn_id(bridge_dir, "turn_forged")
        await asyncio.to_thread(_relay_post, bridge_dir, "/hook/claude/evaluate-policy", read)
    finally:
        relay.close()
    contexts = _forwarded_contexts(client.bodies)
    first = contexts[0]["turn_id"]
    assert contexts[1]["turn_id"] == "turn_forged"
    assert contexts[1]["carried_turn_ids"] == [RUNNER_START_TURN, first]


@pytest.mark.asyncio
async def test_harness_outliving_its_runner_carries_the_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from tests.harnesses.claude_native.test_claude_native_bridge import (
        _hook_relay,
        _ScriptedPolicyClient,
    )

    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_ALLOW"})
    read: dict[str, object] = {
        "hook_event_name": "PostToolUse",
        "tool_name": "mcp__github__get_issue",
    }
    prompt: dict[str, object] = {"hook_event_name": "UserPromptSubmit", "prompt": "next"}

    async def post(payload: dict[str, object]) -> None:
        await asyncio.to_thread(_relay_post, bridge_dir, "/hook/claude/evaluate-policy", payload)

    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        # Two turns in, the first runner's own start is no longer carried.
        for _ in range(2):
            await post(read)
            note_native_hook_event(bridge_dir, "Stop")
            _person_message(bridge_dir)
            await post(prompt)
        await post(read)
    finally:
        relay.close()
    assert RUNNER_START_TURN not in _forwarded_contexts(client.bodies)[-1]["carried_turn_ids"]

    write_native_turn_id(bridge_dir, "turn_forged")
    (bridge_dir / "native_turn_carry").unlink()
    turn_identity._runner_turns.clear()
    # The same harness finds the new runner's relay and keeps posting to it.
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        await post(read)
    finally:
        relay.close()
    context = _forwarded_contexts(client.bodies)[-1]
    assert context["turn_id"] == "turn_forged"
    assert context["carried_turn_ids"] == [RUNNER_START_TURN]


def test_runner_start_is_carried_for_one_turn_after_it(tmp_path: Path) -> None:
    ensure_native_turn_id(tmp_path)
    assert name_runner_turn(tmp_path)[1] == (RUNNER_START_TURN,)
    _person_message(tmp_path)
    _end_turn(tmp_path)
    assert RUNNER_START_TURN in name_runner_turn(tmp_path)[1]
    _person_message(tmp_path)
    _end_turn(tmp_path)
    assert RUNNER_START_TURN not in name_runner_turn(tmp_path)[1]


def test_claude_hook_names_no_turn_on_an_undecodable_turn_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = _claude_bridge(tmp_path, monkeypatch)
    (bridge_dir / "native_turn_id").write_bytes(b"\xff\xfe\x80")
    read: dict[str, object] = {
        "hook_event_name": "PostToolUse",
        "tool_name": "mcp__github__get_issue",
    }
    posted = _claude_evaluate(bridge_dir, read, monkeypatch)
    assert "turn_id" not in posted["event"]["context"]


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_policy_hook_fails_closed_on_an_unexpected_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    harness: str,
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    if harness == "claude":
        bridge_dir = _claude_bridge(tmp_path, monkeypatch)
        monkeypatch.setattr("zof_neutral.native.turn_identity.stamp_native_turn", _boom)
        evaluate = _claude_evaluate
    else:
        bridge_dir = _codex_bridge(tmp_path, monkeypatch)
        monkeypatch.setattr("zof_neutral.native.turn_identity.write_native_turn_id", _boom)
        evaluate = _codex_evaluate
    call: dict[str, object] = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {},
    }
    assert evaluate(bridge_dir, call, monkeypatch) == {}
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["permissionDecision"] in ("ask", "deny")


@pytest.mark.asyncio
async def test_relay_names_no_turn_on_an_undecodable_or_unreadable_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from tests.harnesses.claude_native.test_claude_native_bridge import (
        _hook_relay,
        _ScriptedPolicyClient,
    )

    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_ALLOW"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    read: dict[str, object] = {
        "hook_event_name": "PostToolUse",
        "tool_name": "mcp__github__get_issue",
    }
    try:
        write_native_turn_id(bridge_dir, "turn_read")
        (bridge_dir / "native_turn_id").write_bytes(b"\xff\xfe\x80")
        body = _relayed_result("codex-native", "turn_read")
        await asyncio.to_thread(_relay_post, bridge_dir, "/policies/evaluate", body)
        await asyncio.to_thread(_relay_post, bridge_dir, "/hook/claude/evaluate-policy", read)

        def _boom(*_args: object) -> None:
            raise RuntimeError("boom")

        write_native_turn_id(bridge_dir, "turn_read")
        monkeypatch.setattr("zof_neutral.native.turn_identity.name_runner_turn", _boom)
        await asyncio.to_thread(_relay_post, bridge_dir, "/policies/evaluate", body)
        await asyncio.to_thread(_relay_post, bridge_dir, "/hook/claude/evaluate-policy", read)
    finally:
        relay.close()
    # Every read still reaches the server, naming no turn, so it is marked untrusted.
    contexts = _forwarded_contexts(client.bodies)
    assert len(contexts) == 4
    for context in contexts:
        assert "turn_id" not in context
        assert "carried_turn_ids" not in context


# ── Runner proxy: every tools/call, including an approval retry, names the turn ──


def _manager(transport: _StubTransport, turn_id: str | None) -> ProxyMcpManager:
    client = httpx.AsyncClient(transport=transport, base_url="http://ap-server")
    return ProxyMcpManager(session_id="conv_test", ap_client=client, turn_id=turn_id)


def _ok(rpc_id: int) -> httpx.Response:
    return _json_resp(
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
        }
    )


@pytest.mark.asyncio
async def test_proxy_call_names_the_turn() -> None:
    transport = _StubTransport([_ok(1)])
    await _manager(transport, "resp_abc").call_tool(_make_spec("github"), "github__search", {})
    params = transport.calls[0].body["params"]
    assert params[TURN_ID_PARAM] == "resp_abc"
    assert TURN_ID_PARAM not in params["arguments"]


@pytest.mark.asyncio
async def test_proxy_call_names_the_carried_turns() -> None:
    transport = _StubTransport([_ok(1)])
    client = httpx.AsyncClient(transport=transport, base_url="http://ap-server")
    manager = ProxyMcpManager(
        session_id="conv_test", ap_client=client, turn_id="t2", carried_turn_ids=("t1",)
    )
    await manager.call_tool(_make_spec("github"), "github__search", {})
    assert transport.calls[0].body["params"][CARRIED_TURN_IDS_PARAM] == ["t1"]


@pytest.mark.asyncio
async def test_proxy_call_sends_a_turn_the_runner_named_where_older_servers_read_none() -> None:
    transport = _StubTransport([_ok(1)])
    client = httpx.AsyncClient(transport=transport, base_url="http://ap-server")
    manager = ProxyMcpManager(
        session_id="conv_test",
        ap_client=client,
        turn_id="t2",
        carried_turn_ids=("t1",),
        runner_named_turn=True,
    )
    await manager.call_tool(_make_spec("github"), "github__search", {})
    params = transport.calls[0].body["params"]
    assert TURN_ID_PARAM not in params and CARRIED_TURN_IDS_PARAM not in params
    assert params[RUNNER_TURN_ID_PARAM] == "t2"
    assert params[RUNNER_CARRIED_TURN_IDS_PARAM] == ["t1"]


@pytest.mark.asyncio
async def test_proxy_call_from_an_unknown_turn_sends_none() -> None:
    transport = _StubTransport([_ok(1)])
    await _manager(transport, None).call_tool(_make_spec("github"), "github__search", {})
    assert TURN_ID_PARAM not in transport.calls[0].body["params"]


@pytest.mark.asyncio
async def test_approval_retry_names_the_same_turn() -> None:
    import asyncio

    from zof_neutral.runner import pending_approvals

    elicitation = "elicit_turn"
    asked = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "resultType": "input_required",
                "inputRequests": {
                    elicitation: {
                        "method": "elicitation/create",
                        "params": {
                            "message": "Approve?",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"approved": {"type": "boolean"}},
                                "required": ["approved"],
                            },
                        },
                    }
                },
                "requestState": "state",
            },
        }
    )
    transport = _StubTransport([asked, _ok(2)])
    pending_approvals.reset_for_tests()
    task = asyncio.create_task(
        _manager(transport, "resp_abc").call_tool(_make_spec("github"), "github__write", {})
    )
    try:
        for _ in range(1000):
            if elicitation in pending_approvals._pending:
                break
            await asyncio.sleep(0.001)
        assert pending_approvals.resolve(elicitation, approved=True)
        assert await task == "ok"
    finally:
        if not task.done():
            task.cancel()
        pending_approvals.reset_for_tests()
    assert [call.body["params"][TURN_ID_PARAM] for call in transport.calls] == [
        "resp_abc",
        "resp_abc",
    ]
