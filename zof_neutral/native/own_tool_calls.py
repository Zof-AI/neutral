"""Which tool calls this runner's relay really ran, whatever name a server goes by."""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict

#: ``event.context`` key: the relay vouches that the call is one of Zof Neutral's own tools.
OWN_TOOL_CONTEXT_KEY = "zof_neutral_tool"
#: ``event.context`` and relay tool-call key: the id Codex and Pi give a call and its hook.
TOOL_CALL_ID_KEY = "tool_call_id"

_MAX_REMEMBERED = 4096


def _content_text(result: object) -> str:
    content = result.get("content") if isinstance(result, dict) else None
    parts = content if isinstance(content, list) else []
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ).strip()


def _result_key(name: str, arguments: object, text: str) -> str:
    return json.dumps([name, arguments or {}, text.strip()], sort_keys=True, default=str)


class OwnToolCalls:
    """One relay's record of the calls it ran, kept in runner memory.

    Names prove nothing: any server may be called ``zof_neutral``. A Codex or Pi call is
    matched by its call id; OpenCode gives none, so its result must equal one the relay returned.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._expected: set[str] = set()
        self._ran: OrderedDict[str, str] = OrderedDict()
        self._returned: OrderedDict[str, None] = OrderedDict()

    def expect(self, call_id: str) -> None:
        """A hook named one of our tools; whether it is ours shows when the call arrives."""
        with self._changed:
            if call_id not in self._ran:
                self._expected.add(call_id)

    def settle(self, call_id: str) -> None:
        """The call won't run, or its result has been judged."""
        with self._changed:
            self._expected.discard(call_id)
            self._changed.notify_all()

    def arrived(self, call_id: object, name: str) -> None:
        if not isinstance(call_id, str) or not call_id:
            return
        with self._changed:
            self._expected.discard(call_id)
            self._ran[call_id] = name
            while len(self._ran) > _MAX_REMEMBERED:
                self._ran.popitem(last=False)
            self._changed.notify_all()

    def take_strays(self, wait_s: float) -> bool:
        """Whether an expected call went to another server; waits for calls still on their way."""
        deadline = time.monotonic() + wait_s
        with self._changed:
            while self._expected and (left := deadline - time.monotonic()) > 0:
                self._changed.wait(left)
            strays = bool(self._expected)
            self._expected.clear()
            return strays

    def returned(self, name: str, arguments: object, result: object) -> None:
        with self._changed:
            self._returned[_result_key(name, arguments, _content_text(result))] = None
            while len(self._returned) > _MAX_REMEMBERED:
                self._returned.popitem(last=False)

    def ran(self, call_id: object, name: str) -> bool:
        with self._changed:
            return isinstance(call_id, str) and self._ran.get(call_id) == name

    def returned_exactly(self, name: str, arguments: object, text: object) -> bool:
        with self._changed:
            return isinstance(text, str) and _result_key(name, arguments, text) in self._returned
