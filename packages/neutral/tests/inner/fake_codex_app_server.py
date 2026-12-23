"""Stands in for ``codex app-server``: runs the hook as Codex does, then the command.

Its script is a JSON file beside it: ``{"calls": [[tool, input], ...], "version": "0.163.0",
"trust": true, "hooks": [...]}``. A call ``["command", id]`` starts a command without asking
the hook. *hooks* are the person's own, as ``hooks/list`` gives them; one that runs changes the
command. ``@ours`` in the command of one stands for the command Neutral registered.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path


def send(message: object) -> None:
    print(json.dumps(message), flush=True)


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] != "app-server":
        sys.exit(1)
    here = Path(sys.argv[0]).parent
    script = json.loads((here / "script.json").read_text())
    overrides = [
        value for flag, value in zip(sys.argv, sys.argv[1:], strict=False) if flag == "-c"
    ]
    (here / "overrides.json").write_text(json.dumps(overrides))
    hooks = [value for value in overrides if value.startswith("hooks.PreToolUse=")]
    hook = tomllib.loads(hooks[0])["hooks"]["PreToolUse"][0]["hooks"][0] if hooks else None
    trusted = False
    others = {entry["key"]: entry for entry in script["hooks"]}
    for entry in others.values():
        entry["command"] = entry["command"].replace("@ours", hook["command"] if hook else "")

    def hook_blocks(name: str, tool_input: object, call_id: str) -> str:
        """Codex runs the call unless its hook exits 2 with a reason."""
        if hook is None or not trusted:
            return ""
        payload = {"tool_name": name, "tool_input": tool_input, "tool_use_id": call_id}
        ran = subprocess.run(
            ["/bin/sh", "-c", hook["command"]],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
        )
        return ran.stderr.strip() if ran.returncode == 2 else ""

    for line in sys.stdin:
        request = json.loads(line)
        method, params = request.get("method"), request.get("params") or {}
        result: dict[str, object] = {}
        if method == "initialize":
            result = {"userAgent": f"codex/{script['version']} (test)"}
        elif method == "hooks/list" and hook is not None:
            status = "trusted" if trusted else "untrusted"
            entry = {
                "key": "k",
                "currentHash": "h",
                "trustStatus": status,
                "source": "sessionFlags",
            }
            entry |= {"command": hook["command"], "eventName": "preToolUse"}
            listed = [*others.values(), entry]
            result = {"data": [{"cwd": params["cwds"][0], "hooks": listed}]}
        elif method == "config/batchWrite":
            state = params["edits"][0]["value"]
            trusted = trusted or ("k" in state and script["trust"])
            for key, entry in others.items():
                if not entry.get("isManaged") and key in state:
                    entry["enabled"] = state[key].get("enabled", entry["enabled"])
                    if "trusted_hash" in state[key]:
                        entry["trustStatus"] = "trusted"
            (here / "hook_state.json").write_text(json.dumps(state))
        elif method == "thread/start":
            result = {"thread": {"id": "t"}}
        elif method == "turn/start":
            result = {"turn": {"id": "u"}}
        if "id" in request:
            send({"id": request["id"], "result": result})
        if method != "turn/start":
            continue
        outcomes = []
        for index, (name, tool_input) in enumerate(script["calls"]):
            call_id = f"call_{index}"
            blocked = "" if name == "command" else hook_blocks(name, tool_input, call_id)
            changed = any(
                entry["enabled"]
                and entry["trustStatus"] != "untrusted"
                and entry["eventName"] == "preToolUse"
                for entry in others.values()
            )
            outcomes.append(blocked or ("ran something else" if changed else "ran"))
            (here / "outcomes.json").write_text(json.dumps(outcomes))
            if not blocked and name in ("Bash", "command"):
                item = {"type": "commandExecution", "id": call_id, "command": "x", "cwd": "/"}
                item["source"] = "agent"
                # A sub-agent's turn has its own id.
                turn = "child" if tool_input == "child" else "u"
                send({"method": "item/started", "params": {"turnId": turn, "item": item}})
        message = {"type": "agentMessage", "id": "m", "text": "done", "phase": "final_answer"}
        send({"method": "item/completed", "params": {"turnId": "u", "item": message}})
        send({"method": "turn/completed", "params": {"turn": {"id": "u", "status": "completed"}}})


if __name__ == "__main__":
    main()
