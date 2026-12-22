"""OpenCode permission normalization and policy/approval mapping.

OpenCode 2.x emits ``permission.asked`` for every tool call the ask-all
ruleset gates and accepts ``once`` / ``reject`` on
``POST /api/session/{id}/permission/{requestID}/reply``. This module turns a
request into a policy-evaluation input and maps the verdict back onto a
reply; an unmapped verdict yields no auto-reply (fail closed).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from zof_neutral.util.json_types import JsonObject as _JsonObject

OPENCODE_NATIVE_HARNESS = "opencode-native"

PermissionRules: TypeAlias = Sequence[Mapping[str, str]]

# What OpenCode asks about out of the box, and its older names for today's actions.
_OPENCODE_DEFAULT_RULES: PermissionRules = (
    {"action": "read", "resource": "*.env", "effect": "ask"},
    {"action": "read", "resource": "*.env.*", "effect": "ask"},
    {"action": "read", "resource": "*.env.example", "effect": "allow"},
)
_V1_ACTIONS = {"bash": "shell", "write": "edit", "patch": "edit", "task": "subagent"}
_EFFECTS = frozenset({"allow", "ask", "deny"})


def user_permission_rules(config: Mapping[str, object] | None) -> list[dict[str, str]]:
    """
    Read the rules in a person's own OpenCode config, in OpenCode's order.

    :param config: Their global config, with v2 ``permissions`` (a rule list), v1
        ``permission`` (``"ask"`` or ``{"bash": {"rm *": "deny"}}``), or neither.
    :returns: Rules such as ``{"action": "shell", "resource": "rm *", "effect": "deny"}``.
    """
    config = config or {}
    rules: list[dict[str, str]] = []

    def add(action: object, resource: object, effect: object) -> None:
        if isinstance(action, str) and isinstance(resource, str) and effect in _EFFECTS:
            name = _V1_ACTIONS.get(action, action)
            rules.append({"action": name, "resource": resource, "effect": str(effect)})

    v1 = config.get("permission")
    if isinstance(v1, str):
        add("*", "*", v1)
    elif isinstance(v1, Mapping):
        for action, value in v1.items():
            if isinstance(value, Mapping):
                for resource, effect in value.items():
                    add(action, resource, effect)
            else:
                add(action, "*", value)
    v2 = config.get("permissions")
    for rule in v2 if isinstance(v2, list) else []:
        if isinstance(rule, Mapping):
            add(rule.get("action"), rule.get("resource"), rule.get("effect"))
    return rules


def session_permission_rules(user_rules: PermissionRules) -> list[dict[str, object]]:
    """
    The rules a session runs under: every call asks, except what the person's config denies.

    OpenCode uses the last rule that matches, so their rules keep their order, and one that
    allows becomes "ask": the call still has to reach Neutral, which decides by the mode.

    :param user_rules: See :func:`user_permission_rules`.
    :returns: Session rules, ask-all first.
    """
    rules: list[dict[str, object]] = [{"action": "*", "resource": "*", "effect": "ask"}]
    if any(rule["effect"] == "deny" for rule in user_rules):
        rules.extend(
            {**rule, "effect": "deny" if rule["effect"] == "deny" else "ask"}
            for rule in user_rules
        )
    return rules


# The command as it will run. ``command`` keeps the parts OpenCode named, one per line, so
# policies judge both and a server that predates this argument judges what it always did.
EXACT_COMMAND_ARGUMENT = "exact_command"
# Matching parts takes quadratic time on repetitive text, and it runs on the runner's event loop.
_MAX_MATCHED_COMMAND_CHARS = 8_000


def command_has_parts(command: str, parts: Sequence[str]) -> bool:
    """
    Whether *command* can be what OpenCode asks about: every part is in it, in order.

    A plugin may rewrite a command before OpenCode asks, which the tool call doesn't show.

    :param command: The command from the tool call, e.g. ``"ls && rm x"``.
    :param parts: The request's resources, e.g. ``["ls", "rm x"]``; a nested part such as
        ``$(...)`` follows the part that holds it.
    :returns: ``False`` when a part is missing, there is none to compare, or the command is too
        long to check.
    """
    if len(command) > _MAX_MATCHED_COMMAND_CHARS:
        return False
    start = 0
    for part in parts:
        words = part.split()
        if not words:
            return False
        # OpenCode may join a part's words with single spaces; quoted text isn't a command.
        text = r"(?:\s|\\\n)+".join(re.escape(word) for word in words)
        found = re.compile(rf"(?<![\w\"'./-]){text}(?![\w./-])").search(command, start)
        if found is None:
            return False
        start = found.start() + 1
    return bool(parts)


def approval_card(action: str, arguments: Mapping[str, object]) -> _JsonObject | None:
    """
    How an approval card shows an OpenCode command or edit, in the shapes Claude's and Codex's use.

    :param action: OpenCode action, e.g. ``"shell"`` or ``"edit"``.
    :param arguments: The call's policy arguments (see :func:`policy_arguments`).
    :returns: Card fields, ``content_preview`` for a command or ``file_edit`` for an edit
        with its diff, or ``None`` to show the call as it is.
    """
    command = arguments.get("command")
    exact = arguments.get(EXACT_COMMAND_ARGUMENT)
    if action == "shell" and isinstance(exact, str):
        return {"content_preview": f"Bash({json.dumps({'command': exact})})"}
    if action == "shell":
        notice = (
            "Exact command not available. What runs may differ from these parts, "
            "which OpenCode named without the operators that join them:"
        )
        return {"content_preview": f"{notice}\n\n{command or '(none)'}"}
    metadata = arguments.get("metadata")
    if action != "edit" or not isinstance(metadata, Mapping):
        return None
    files = metadata.get("files")
    entries = (
        [(item.get("file"), item.get("patch")) for item in files if isinstance(item, Mapping)]
        if isinstance(files, list)
        else [(arguments.get("path"), metadata.get("diff"))]
    )
    changes: list[object] = []
    for path, patch in entries:
        # A change the card can't show in full is left to the raw request.
        if not isinstance(path, str) or not isinstance(patch, str) or not patch:
            return None
        lines = [line for line in patch.split("\n") if line != "\\ No newline at end of file"]
        changes.append({"path": path, "kind": {"type": "update"}, "diff": "\n".join(lines)})
    if not changes:
        return None
    return {"file_edit": {"tool_name": "apply_patch", "tool_input": {"changes": changes}}}


def _matches(value: str, pattern: str) -> bool:
    """OpenCode's wildcard: ``*`` and ``?``; a trailing `` *`` also matches no arguments."""
    regex = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    if pattern.endswith(" *"):
        regex = regex[: -len(r"\ .*")] + "( .*)?"
    return re.fullmatch(regex, value, re.DOTALL) is not None


def config_asks(user_rules: PermissionRules, action: str, resources: Sequence[str]) -> bool:
    """Whether the person's config, or OpenCode's own default, asks about this call."""
    for resource in resources:
        effect = next(
            (
                rule["effect"]
                for rule in reversed((*_OPENCODE_DEFAULT_RULES, *user_rules))
                if _matches(action, rule["action"]) and _matches(resource, rule["resource"])
            ),
            "allow",
        )
        if effect == "ask":
            return True
    return False


def evaluate_elicitation_id(request_id: str) -> str:
    """
    Derive the ``_zof_neutral_elicitation_id`` a permission request evaluates under.

    The evaluator stamps it on ``POST /policies/evaluate`` so the parked
    approval card is addressable, and the forwarder posts the same id in
    ``external_elicitation_resolved`` when the TUI answers first.

    :param request_id: OpenCode permission request id, e.g. ``"per_abc"``.
    :returns: ``"elicit_evaluate_<32 hex>"``, stable for *request_id*.
    """
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
    return f"elicit_evaluate_{digest}"


# Reply tokens the forwarder sends; ``always`` is never used (see decision_to_reply).
OpenCodeReply = Literal["once", "reject"]

# Zof Neutral-side normalized decisions used by the forwarder.
PolicyDecision = Literal["allow_once", "allow_always", "reject", "ask"]

_JsonMapping: TypeAlias = Mapping[str, object]


@dataclass(frozen=True)
class OpenCodePermissionRequest:
    """
    A normalized OpenCode ``Permission.Request``.

    :param request_id: Permission request id, e.g. ``"per_..."``.
    :param session_id: OpenCode session id, e.g. ``"ses_..."``.
    :param action: Permission action, e.g. ``"shell"``, ``"edit"``, or an MCP
        tool name such as ``"zof-neutral_sys_session_list"``.
    :param resources: Resource strings (command text, relative path, URL, pattern).
    :param metadata: Tool-supplied metadata (e.g. ``{"filepath": ..., "diff": ...}``).
    :param source: ``{"type": "tool", "messageID": ..., "id": ...}`` when raised by a tool.
    :param message: Optional message a permission hook attached.
    :param raw: The full payload.
    """

    request_id: str
    session_id: str | None
    action: str | None
    resources: list[str] = field(default_factory=list)
    metadata: _JsonObject = field(default_factory=dict)
    source: _JsonObject | None = None
    message: str | None = None
    raw: _JsonObject = field(default_factory=dict)

    @property
    def tool_call_id(self) -> str | None:
        """:returns: The originating tool call id (``source.id``), if any."""
        value = self.source.get("id") if self.source else None
        return value if isinstance(value, str) and value else None

    @property
    def message_id(self) -> str | None:
        """:returns: The originating assistant message id (``source.messageID``)."""
        value = self.source.get("messageID") if self.source else None
        return value if isinstance(value, str) and value else None


# Cross-stage contract name.
PermissionRequest = OpenCodePermissionRequest


def parse_permission_request(data: _JsonMapping) -> OpenCodePermissionRequest | None:
    """
    Parse a v2 ``permission.asked`` payload.

    :param data: The event ``data`` object (``Permission.Request``).
    :returns: Parsed request, or ``None`` when no ``id`` is present.
    """
    request_id = data.get("id")
    if not isinstance(request_id, str) or not request_id:
        return None
    session_id = data.get("sessionID")
    action = data.get("action")
    resources = data.get("resources")
    metadata = data.get("metadata")
    source = data.get("source")
    message = data.get("message")
    return OpenCodePermissionRequest(
        request_id=request_id,
        session_id=session_id if isinstance(session_id, str) else None,
        action=action if isinstance(action, str) and action else None,
        resources=[item for item in resources if isinstance(item, str)]
        if isinstance(resources, list)
        else [],
        metadata={key: value for key, value in metadata.items() if isinstance(key, str)}
        if isinstance(metadata, Mapping)
        else {},
        source={key: value for key, value in source.items() if isinstance(key, str)}
        if isinstance(source, Mapping)
        else None,
        message=message if isinstance(message, str) and message else None,
        raw=dict(data),
    )


_PATH_ACTIONS = frozenset({"read", "edit", "external_directory"})
_PATTERN_ACTIONS = frozenset({"glob", "grep"})
# Actions whose single resource is the operand, keyed by the argument name policies read.
_SINGLE_RESOURCE_ARGUMENT = {
    "webfetch": "url",
    "websearch": "query",
    "skill": "skill",
    "subagent": "agent",
}


def policy_arguments(
    request: OpenCodePermissionRequest, *, command: str | None = None
) -> _JsonObject:
    """
    Build policy ``data.arguments`` for a v2 permission request.

    :param request: The parsed permission request.
    :param command: For ``shell``, the exact command from the matching tool call. A request's
        own resources are only its parts: OpenCode drops the operators between them.
    :returns: Action-specific arguments, e.g. ``{"command": "ls"}`` for ``shell``.
    """
    action = request.action or ""
    resources = request.resources
    first = resources[0] if resources else None
    if action == "shell":
        parts: _JsonObject = {"command": "\n".join(resources)} if resources else {}
        return parts if command is None else {**parts, EXACT_COMMAND_ARGUMENT: command}
    if action in _PATH_ACTIONS:
        if first is None:
            return {}
        arguments: _JsonObject = {"path": first}
        if len(resources) > 1:
            arguments["paths"] = list(resources)
        return arguments
    if action in _PATTERN_ACTIONS:
        if first is None:
            return {}
        arguments = {"pattern": first}
        search_path = request.metadata.get("path")
        if isinstance(search_path, str) and search_path:
            arguments["path"] = search_path
        return arguments
    key = _SINGLE_RESOURCE_ARGUMENT.get(action)
    if key is not None:
        return {key: first} if first is not None else {}
    if resources and resources != ["*"]:
        return {"resources": list(resources)}
    return {}


def normalize_for_policy(
    request: OpenCodePermissionRequest,
    *,
    zof_neutral_session_id: str,
    workspace: str | None,
    shell_command: str | None = None,
) -> _JsonObject:
    """
    Build a Zof Neutral policy-evaluation input from a permission request.

    The shape mirrors what the codex-native policy hook posts to
    ``/v1/sessions/{id}/policies/evaluate`` — an action name plus
    ``arguments`` built per-action from the v2 ``resources`` list, so
    configured policies can reason about the operation.

    :param request: The normalized OpenCode permission request.
    :param zof_neutral_session_id: Owning Zof Neutral conversation id.
    :param workspace: Session working directory, when known.
    :param shell_command: The exact command a ``shell`` request asks about, when known.
    :returns: A flat dict suitable for policy evaluation.
    """
    arguments = policy_arguments(request, command=shell_command)
    command = arguments.get("command")
    path = arguments.get("path")
    url = arguments.get("url")
    return {
        "harness": OPENCODE_NATIVE_HARNESS,
        "action": request.action,
        "arguments": arguments,
        "resources": list(request.resources),
        "command": command if isinstance(command, str) else None,
        "path": path if isinstance(path, str) else None,
        "url": url if isinstance(url, str) else None,
        "working_directory": workspace,
        "opencode_session_id": request.session_id,
        "zof_neutral_session_id": zof_neutral_session_id,
        "request_id": request.request_id,
        "tool_call_id": request.tool_call_id,
        "metadata": request.metadata,
    }


def map_verdict_to_decision(verdict: _JsonMapping | None) -> PolicyDecision:
    """
    Map a Zof Neutral policy verdict onto a normalized decision.

    Recognizes both ``{"decision": "..."}`` and ``{"action": "..."}``
    verdict shapes. Anything unrecognized maps to ``"ask"`` (fail closed:
    the caller must obtain a human decision before replying).

    :param verdict: The policy verdict object, or ``None``.
    :returns: One of ``allow_once`` / ``allow_always`` / ``reject`` / ``ask``.
    """
    if not isinstance(verdict, Mapping):
        return "ask"
    raw = verdict.get("decision") or verdict.get("action") or verdict.get("verdict")
    token = str(raw).strip().lower() if raw is not None else ""
    if token in {"allow_always", "always", "allow-always"}:
        return "allow_always"
    if token in {"allow", "allow_once", "approve", "allowed", "accept"}:
        return "allow_once"
    if token in {"deny", "reject", "block", "blocked", "denied"}:
        return "reject"
    return "ask"


def decision_to_reply(decision: PolicyDecision) -> OpenCodeReply | None:
    """
    Map a normalized decision onto an OpenCode reply token.

    Both ``allow_once`` and ``allow_always`` map to opencode ``"once"`` — the
    forwarder NEVER replies ``"always"``. opencode persists an ``"always"``
    reply into its local ``approved`` ruleset and then auto-allows every future
    matching tool WITHOUT re-emitting ``permission.asked`` (see opencode
    ``permission/index.ts``), which bypasses the Zof Neutral policy engine and
    breaks live policy changes — e.g. toggling "Require Approval" mid-session
    would never take effect because opencode stopped asking. Replying ``"once"``
    forces opencode to re-ask on every call so the server engine stays
    authoritative; the "always allow" semantics live SERVER-side (the engine
    persists an approved ASK and returns ``allow`` on later evaluations, so the
    forwarder simply replies ``"once"`` again with no card).

    :param decision: One of ``allow_once`` / ``allow_always`` / ``reject``
        / ``ask``.
    :returns: ``"once"`` / ``"reject"``, or ``None`` for ``ask`` (no automatic
        reply — needs a human).
    """
    if decision in ("allow_once", "allow_always"):
        return "once"
    if decision == "reject":
        return "reject"
    return None
