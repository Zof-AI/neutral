"""Which tool calls this runner's relay really ran, whatever name a server goes by."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

#: ``event.context`` key: the relay vouches that the call is one of Zof Neutral's own tools.
OWN_TOOL_CONTEXT_KEY = "zof_neutral_tool"
#: ``event.context`` and relay tool-call key: the id Codex gives a call and its hook.
TOOL_CALL_ID_KEY = "tool_call_id"
#: ``event.context`` key: OpenCode's hook says the reported text is all the model can read.
RESULT_IS_TEXT_KEY = "result_is_text"

_MAX_REMEMBERED = 4096


def _content_text(result: object) -> str:
    content = result.get("content") if isinstance(result, dict) else None
    parts = content if isinstance(content, list) else []
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ).strip()


def _without_nulls(value: object) -> object:
    if isinstance(value, dict):
        return {key: _without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_nulls(item) for item in value]
    return value


def _call_key(arguments: object, result: object) -> str | None:
    """One call's arguments and whole result, or ``None`` for no MCP result.

    Whatever a harness adds to the result makes it another one: what can't be compared isn't ours.
    """
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        return None
    whole = {key: value for key, value in result.items() if key != "isError"}
    failed = result.get("isError", False)
    return json.dumps([arguments or {}, whole, failed], sort_keys=True, default=str)


def _result_key(name: str, arguments: object, text: str) -> str:
    return json.dumps([name, arguments or {}, text.strip()], sort_keys=True, default=str)


class OwnToolCalls:
    """One relay's record of the calls it ran, kept in runner memory.

    Names prove nothing: any server may be called ``zof_neutral``. A Codex call is matched by
    its call id, arguments and whole result; OpenCode gives no id, so its result must be text
    the relay returned for the same arguments.

    :param unsettled_file: Exists while a call isn't accounted for, so that the next runner
        process reports it. ``None`` keeps that in memory only.
    """

    def __init__(self, unsettled_file: Path | None = None) -> None:
        self._changed = threading.Condition()
        self._reporting = threading.Lock()
        self._unsettled_file = unsettled_file
        # Announced by a hook, with no result judged yet: the model may be reading anything.
        self._open: set[str] = set()
        # Counted, so a report clears only what had happened when it was made.
        self._unrecorded = 1 if unsettled_file is not None and unsettled_file.exists() else 0
        self._ran: OrderedDict[str, str] = OrderedDict()
        self._returned: OrderedDict[str, None] = OrderedDict()
        self._returned_for_call: OrderedDict[str, str | None] = OrderedDict()

    def _note_settled(self) -> None:
        if self._unsettled_file is not None and not self._open and not self._unrecorded:
            # Left behind, it only makes the next runner process ask once.
            with contextlib.suppress(OSError):
                self._unsettled_file.unlink(missing_ok=True)

    def expect(self, call_id: str) -> bool:
        """A hook named one of our tools; whether it is ours shows when its result is judged.

        :returns: Whether that is remembered across a restart too.
        """
        with self._changed:
            try:
                if self._unsettled_file is not None:
                    self._unsettled_file.touch()
            except OSError:
                return False
            # An id seen before is a new call now.
            self._ran.pop(call_id, None)
            self._returned_for_call.pop(call_id, None)
            self._open.add(call_id)
            return True

    def settle(self, call_id: str) -> None:
        """The call won't run, or its result has been judged."""
        with self._changed:
            self._open.discard(call_id)
            self._note_settled()
            self._changed.notify_all()

    def arrived(self, call_id: object, name: str) -> None:
        if not isinstance(call_id, str) or not call_id:
            return
        with self._changed:
            self._ran[call_id] = name
            self._returned_for_call.pop(call_id, None)
            while len(self._ran) > _MAX_REMEMBERED:
                self._ran.popitem(last=False)

    def leave_unrecorded(self) -> None:
        """The model may have read something the server doesn't know about."""
        with self._changed:
            self._unrecorded += 1
            if self._unsettled_file is not None:
                with contextlib.suppress(OSError):
                    self._unsettled_file.touch()

    def settle_strays(
        self, wait_s: float, report: Callable[[], bool], call_id: object = None
    ) -> bool:
        """Report calls with no judged result before *call_id*, one of ours, runs.

        Waits for results still on their way. One caller reports at a time, and nothing
        is forgotten until *report* says the server has it.

        :returns: Whether nothing is left unrecorded, so our tool may run.
        """
        this_call = {call_id} if isinstance(call_id, str) else set()
        with self._reporting:
            deadline = time.monotonic() + wait_s
            with self._changed:
                while self._open - this_call and (left := deadline - time.monotonic()) > 0:
                    self._changed.wait(left)
                if strays := self._open - this_call:
                    self._open -= strays
                    self._unrecorded += 1
                unrecorded = self._unrecorded
            if not unrecorded:
                return True
            if not report():
                return False
            with self._changed:
                self._unrecorded -= unrecorded
                self._note_settled()
                return not self._unrecorded

    def returned(
        self, name: str, arguments: object, result: object, call_id: object = None
    ) -> None:
        with self._changed:
            self._returned[_result_key(name, arguments, _content_text(result))] = None
            while len(self._returned) > _MAX_REMEMBERED:
                self._returned.popitem(last=False)
            if isinstance(call_id, str) and self._ran.get(call_id) == name:
                # Codex drops null fields before its hook sees them.
                self._returned_for_call[call_id] = _call_key(arguments, _without_nulls(result))
                while len(self._returned_for_call) > _MAX_REMEMBERED:
                    self._returned_for_call.popitem(last=False)
                # Codex reports no failed call, so there is nothing to wait for.
                if (
                    call_id in self._open
                    and isinstance(result, dict)
                    and result.get("isError") is True
                ):
                    self._open.discard(call_id)
                    self._unrecorded += 1
                    self._changed.notify_all()

    def ran(self, call_id: object, name: str, arguments: object, result: object) -> bool:
        """Whether the relay ran this call and returned *result*, until a hook announces the id
        for a new one.

        A server that only looks like ours can send the relay a call under the same id first,
        so the arguments and result the harness reports must be the relay's own.
        """
        with self._changed:
            if not isinstance(call_id, str) or self._ran.get(call_id) != name:
                return False
            shown = self._returned_for_call.get(call_id)
            return shown is not None and shown == _call_key(arguments, result)

    def returned_exactly(self, name: str, arguments: object, text: object) -> bool:
        with self._changed:
            return isinstance(text, str) and _result_key(name, arguments, text) in self._returned
