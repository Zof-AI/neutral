"""Terminal sends from an SDK agent's turn, through the runner app to a real terminal."""

from __future__ import annotations

import asyncio
import json
import shutil
from typing import Any

import httpx
import pytest

from tests.policies.builtins.helpers import tool_call_event
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from zof_neutral.inner.datamodel import TerminalEnvSpec
from zof_neutral.policies.builtins.working_dir import block_working_dir_changes
from zof_neutral.runner import create_runner_app
from zof_neutral.runner.tool_dispatch import execute_tool
from zof_neutral.spec.types import AgentSpec
from zof_neutral.terminal_line import (
    EMPTY_LINE,
    TERMINAL_LINE_KEY,
    TERMINAL_LINE_PARAM,
    TerminalLine,
)
from zof_neutral.terminals.registry import TerminalRegistry

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs a real tmux")

_SESSION = "c7f36aa769270cac30144784fad50acc"
_AGENT = "31ebfedf721b44dabd76f662cb70a400"


async def _run_turn(*sends: dict[str, str]) -> tuple[list[str], list[str], TerminalLine]:
    """Return the verdict on each send, what each returned, and what the line holds after."""
    # ``cat`` only echoes what is typed, so no command in these tests runs.
    spec = AgentSpec(spec_version=1, name="t", terminals={"bash": TerminalEnvSpec(command="cat")})
    registry = TerminalRegistry()
    launched = await registry.launch(_SESSION, "bash", "s1", spec.terminals["bash"])
    assert launched is not None
    instance = registry.get(_SESSION, "bash", "s1")
    assert instance is not None
    calls = [
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "status": "action_required",
                "name": "sys_terminal_send",
                "call_id": f"call_{number}",
                "arguments": json.dumps({"terminal": "bash", "session": "s1", **send}),
            },
        }
        for number, send in enumerate(sends)
    ]
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        *map(_sse, calls),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    verdicts: list[str] = []
    outputs: list[str] = []
    all_judged = asyncio.Event()

    async def server(request: httpx.Request) -> httpx.Response:
        """Judge the call as the server does, then have the runner run it."""
        if not request.url.path.endswith("/mcp"):
            return httpx.Response(404, json={})
        body = json.loads(request.content)
        params = body["params"]
        line = params[TERMINAL_LINE_PARAM]
        event: Any = tool_call_event(params["name"], params["arguments"])
        event["data"][TERMINAL_LINE_KEY] = line
        answer = block_working_dir_changes()(event)
        verdicts.append(str(answer["result"]) if answer else "ALLOW")
        if len(verdicts) == len(sends):
            all_judged.set()
        await all_judged.wait()
        execute = {"name": params["name"], "arguments": params["arguments"]}
        async with _runner_client(app) as client:
            ran = await client.post(
                f"/v1/sessions/{_SESSION}/mcp/execute",
                json={"method": "tools/call", "params": {**execute, TERMINAL_LINE_PARAM: line}},
            )
        output = json.dumps(ran.json())
        outputs.append(output)
        content = [{"type": "text", "text": output}]
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": content}}
        )

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    transport = httpx.MockTransport(server)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as server_client:
        app = create_runner_app(
            process_manager=_FakeProcessManager(_ScriptedHarnessClient(frames)),  # type: ignore[arg-type]
            spec_resolver=resolve,
            server_client=server_client,
            terminal_registry=registry,
        )
        try:
            async with _runner_client(app) as client:
                started = await client.post(
                    f"/v1/sessions/{_SESSION}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "agent_id": _AGENT,
                        "model": "t",
                        "content": [{"type": "input_text", "text": "hi"}],
                        "harness": "openai-agents",
                    },
                )
                assert started.status_code == 202
                async with asyncio.timeout(20):
                    while len(outputs) < len(sends):
                        await asyncio.sleep(0.05)
            return verdicts, outputs, instance.line
        finally:
            await registry.close(_SESSION, "bash", "s1")


async def test_harmless_command_runs_without_asking() -> None:
    verdicts, outputs, _ = await _run_turn({"text": "ls"})
    assert verdicts == ["ALLOW"]
    assert "sent" in outputs[0]
    assert "nothing was sent" not in outputs[0]


async def test_calls_of_one_turn_never_add_up_to_a_command_nobody_judged() -> None:
    verdicts, outputs, line = await _run_turn({"text": "c", "keys": ""}, {"text": "d /srv"})
    # Each is harmless on the empty line it was judged with.
    assert verdicts == ["ALLOW", "ALLOW"]
    refused = [output for output in outputs if "nothing was sent" in output]
    # Whichever ran first, the two were never submitted as one command.
    assert refused or line.parts == ("c",)


@pytest.mark.parametrize("changed", [False, True])
async def test_background_send_runs_only_on_the_line_it_was_judged_with(changed: bool) -> None:
    spec = AgentSpec(spec_version=1, name="t", terminals={"bash": TerminalEnvSpec(command="cat")})
    registry = TerminalRegistry()
    await registry.launch(_SESSION, "bash", "s1", spec.terminals["bash"])
    instance = registry.get(_SESSION, "bash", "s1")
    assert instance is not None
    judged: list[object] = []

    def server(request: httpx.Request) -> httpx.Response:
        judged.append(json.loads(request.content)["event"]["data"][TERMINAL_LINE_KEY])
        if changed:
            instance.line = TerminalLine(("ec",))
        return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})

    inbox: asyncio.Queue[Any] = asyncio.Queue()
    send = {"terminal": "bash", "session": "s1", "text": "ho hi"}
    transport = httpx.MockTransport(server)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
            await execute_tool(
                tool_name="sys_call_async",
                arguments=json.dumps({"tool": "sys_terminal_send", "args": json.dumps(send)}),
                server_client=client,
                terminal_registry=registry,
                agent_spec=spec,
                conversation_id=_SESSION,
                session_inbox=inbox,
                session_async_tasks={},
            )
            async with asyncio.timeout(20):
                result = await inbox.get()
    finally:
        await registry.close(_SESSION, "bash", "s1")
    assert judged == [EMPTY_LINE.to_wire()]
    assert ("nothing was sent" in result["output"]) is changed


@pytest.mark.parametrize(
    ("version", "sent", "logged"),
    [
        # What a released server without these checks answers.
        (httpx.Response(200, json={"version": "0.28.0"}), True, 1),
        (httpx.Response(200, json={"version": "x", "capabilities": ["terminal_line"]}), False, 0),
        # Nobody can tell what this server supports.
        (httpx.Response(503), False, 0),
        (httpx.Response(200, text="<html>"), False, 0),
        (httpx.Response(200, json={"capabilities": []}), False, 0),
    ],
)
async def test_send_without_a_line_runs_only_for_a_server_that_has_none(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    version: httpx.Response,
    sent: bool,
    logged: int,
) -> None:
    monkeypatch.setattr("zof_neutral.runner.terminal_lines._logged_old_server", False)
    spec = AgentSpec(spec_version=1, name="t", terminals={"bash": TerminalEnvSpec(command="cat")})
    registry = TerminalRegistry()
    await registry.launch(_SESSION, "bash", "s1", spec.terminals["bash"])

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(version.status_code, content=version.content)
        return httpx.Response(404, json={})

    async def resolve(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    transport = httpx.MockTransport(server)
    arguments = {"terminal": "bash", "session": "s1", "text": "ls"}
    call = {"name": "sys_terminal_send", "arguments": arguments}
    outputs = []
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://server") as upstream:
            app = create_runner_app(
                process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
                spec_resolver=resolve,
                server_client=upstream,
                terminal_registry=registry,
            )
            async with _runner_client(app) as client:
                session = {"session_id": _SESSION, "agent_id": _AGENT}
                assert (await client.post("/v1/sessions", json=session)).status_code == 201
                for _ in range(2):
                    ran = await client.post(
                        f"/v1/sessions/{_SESSION}/mcp/execute",
                        json={"method": "tools/call", "params": call},
                    )
                    outputs.append(ran.json()["result"]["output"])
                line = await client.post(
                    f"/v1/sessions/{_SESSION}/mcp/execute",
                    json={"method": "terminal/line", "params": call},
                )
    finally:
        await registry.close(_SESSION, "bash", "s1")
    expected = '"status": "sent"' if sent else "nothing was sent"
    assert all(expected in output for output in outputs), outputs
    assert (
        sum(
            "terminal" in record.getMessage()
            for record in caplog.records
            if record.name.endswith("terminal_lines")
        )
        == logged
    )
    assert line.json() == {"result": EMPTY_LINE.to_wire()}
