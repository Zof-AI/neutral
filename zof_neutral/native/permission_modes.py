"""Native permission modes accepted by automations and their launch arguments."""

from collections.abc import Mapping, Sequence

# The mode a new OpenCode session runs in. The server acts on it for every tool call, so a
# session without it (started before modes existed, or by an automation) never asks.
OPENCODE_NATIVE_MODE_LABEL_KEY = "zof_neutral.opencode_native.permission_mode"
OPENCODE_NATIVE_HARNESS = "opencode-native"
# How OpenCode spells Neutral's own tools. Another tool server can be named to match, so this
# only decides whether a call asks first, never whether its result is trusted.
OPENCODE_OWN_TOOL_PREFIX = "zof-neutral_"

# Keep these mappings aligned with the web permission constants in
# claudePermissionMode.ts and nativeHarnessModes.ts.
PERMISSION_LAUNCH_ARGS: dict[str, dict[str, list[str]]] = {
    "claude-native": {
        "default": ["--permission-mode", "default"],
        "auto": ["--permission-mode", "auto"],
        "acceptEdits": ["--permission-mode", "acceptEdits"],
        "plan": ["--permission-mode", "plan"],
        "dontAsk": ["--permission-mode", "dontAsk"],
        "bypassPermissions": ["--permission-mode", "bypassPermissions"],
    },
    "codex-native": {
        "default": [],
        "ask-for-approval": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="user"',
        ],
        "approve-for-me": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="auto_review"',
        ],
        "full-access": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
        "read-only": ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
        "bypass": [],
    },
    "cursor-native": {
        "default": [],
        "auto-review": ["--auto-review"],
        "plan": ["--mode", "plan"],
        "ask": ["--mode", "ask"],
        "yolo": ["--yolo"],
    },
    "antigravity-native": {"default": [], "skip": ["--dangerously-skip-permissions"]},
    # OpenCode's own flag. "default" asks before edits and commands.
    OPENCODE_NATIVE_HARNESS: {"default": [], "skip": ["--auto"]},
    "devin-native": {
        "normal": ["--permission-mode", "normal"],
        "accept-edits": ["--permission-mode", "accept-edits"],
        "smart": ["--permission-mode", "smart"],
        "dangerous": ["--permission-mode", "dangerous"],
    },
}

# Shared by every rejection of an automation's permission_mode.
AGENT_DEFAULT_PERMISSION_MODE_HINT = "JSON null (not the string 'null') for the agent default"

# Modes that skip the approval prompt (``dontAsk`` denies instead, by rules the server
# cannot see). An automation runs in one only when the task itself selects it, never
# through an agent default or a reused session's live mode.
APPROVAL_SKIPPING_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        "bypassPermissions",  # claude-native, claude-sdk, acp
        "dontAsk",  # claude-native
        "full-access",  # codex-native
        "bypass",  # codex-native
        "yolo",  # cursor-native
        "skip",  # antigravity-native, opencode-native
        "dangerous",  # devin-native
    }
)


def created_session_launch_args(harness: str | None, mode: str) -> list[str] | None:
    """
    Launch args for a session created with ``permission_mode``, e.g. by ``sys_session_create``.

    The creating agent chooses the mode, and what it reads (a ticket, a message)
    can try to steer that choice, so a mode that skips approval is refused: the
    new session keeps an approval prompt or the harness's own reviewer.

    :param harness: The new session's canonical harness, e.g. ``"codex-native"``.
    :param mode: A mode in that harness's vocabulary, e.g. ``"approve-for-me"``.
    :returns: The CLI args, or ``None`` when the mode is the harness's own default.
    :raises ValueError: The mode skips approval, or the harness doesn't offer it.
    """
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise ValueError(
            f"permission_mode {mode!r} skips approval, which a created session can't use; "
            "choose a mode that asks for approval or uses the harness's reviewer"
        )
    modes = PERMISSION_LAUNCH_ARGS.get(harness or "", {})
    if mode not in modes:
        choices = [name for name in modes if name not in APPROVAL_SKIPPING_PERMISSION_MODES]
        supported = f"use one of {', '.join(map(repr, choices))}" if choices else "omit it"
        raise ValueError(
            f"permission_mode {mode!r} is not a mode of {harness or 'this agent'!r}; {supported}"
        )
    return list(modes[mode]) or None


# The shared meaning of each mode across harness vocabularies. Keep aligned with
# ``PERMISSION_MODE_CONCEPTS`` in nativeHarnessModes.ts, which draws the mode icons.
PERMISSION_MODE_CONCEPTS: dict[str, dict[str, str]] = {
    "claude-native": {
        "default": "manual",
        "auto": "automatic",
        "acceptEdits": "edit-automatic",
        "plan": "read-only",
        "dontAsk": "deny",
        "bypassPermissions": "full-access",
    },
    "codex-native": {
        "default": "manual",
        "ask-for-approval": "manual",
        "approve-for-me": "automatic",
        "full-access": "full-access",
        "read-only": "read-only",
        "bypass": "full-access",
    },
    "cursor-native": {
        "default": "manual",
        "auto-review": "automatic",
        "plan": "read-only",
        "ask": "read-only",
        "yolo": "full-access",
    },
    "antigravity-native": {"default": "manual", "skip": "full-access"},
    OPENCODE_NATIVE_HARNESS: {"default": "manual", "skip": "full-access"},
}


def opencode_mode_labels(
    harness: str | None,
    launch_args: Sequence[str] | None,
    *started_by: Mapping[str, str] | None,
) -> dict[str, str]:
    """The label that puts a new session in the mode its launch args select.

    :param harness: The session's canonical harness; any but OpenCode gets no label.
    :param launch_args: Its launch args, e.g. ``["--auto"]`` to run without asking.
    :param started_by: Labels of the sessions that start it. An OpenCode chat that asks can't
        start one that doesn't.
    :returns: ``{OPENCODE_NATIVE_MODE_LABEL_KEY: "default" | "skip"}``, or ``{}``.
    """
    if harness != OPENCODE_NATIVE_HARNESS:
        return {}
    asks = "--auto" not in (launch_args or ()) or any(
        (labels or {}).get(OPENCODE_NATIVE_MODE_LABEL_KEY) == "default" for labels in started_by
    )
    return {OPENCODE_NATIVE_MODE_LABEL_KEY: "default" if asks else "skip"}


# A child spawned to do work inherits these. A planning or read-only parent's
# child would stop to ask before its first edit, so those modes stay with the parent.
_INHERITED_PERMISSION_CONCEPTS: frozenset[str] = frozenset(
    {"manual", "automatic", "edit-automatic"}
)


def inherited_permission_mode(
    parent_harness: str, parent_mode: str, child_harness: str | None
) -> str | None:
    """
    The mode a sub-agent inherits from its parent's live permission mode.

    The same harness keeps the parent's mode. Another harness gets its one mode
    with the same concept, e.g. Claude Code ``auto`` becomes Codex ``approve-for-me``.
    Approval-skipping, planning and read-only modes, and a parent's harness
    default, aren't inherited.

    :param parent_harness: The parent's canonical harness, e.g. ``"claude-native"``.
    :param parent_mode: The parent's current mode in that harness, e.g. ``"auto"``.
    :param child_harness: The child's canonical harness, e.g. ``"codex-native"``.
    :returns: A mode in the child's vocabulary, or ``None`` to keep its default.
    """
    if parent_mode == "default" or parent_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return None
    concept = PERMISSION_MODE_CONCEPTS.get(parent_harness, {}).get(parent_mode)
    if concept not in _INHERITED_PERMISSION_CONCEPTS:
        return None
    if child_harness == parent_harness:
        return parent_mode
    matches = [
        mode
        for mode, mode_concept in PERMISSION_MODE_CONCEPTS.get(child_harness or "", {}).items()
        if mode_concept == concept and mode != "default"
    ]
    return matches[0] if len(matches) == 1 else None


# Each harness's modes from the one that lets the agent do least. Claude Code's ``dontAsk``
# follows rules the server can't see, so it has no place here.
_MODES_STRICTEST_FIRST: dict[str, tuple[str, ...]] = {
    "claude-native": ("plan", "default", "acceptEdits", "auto", "bypassPermissions"),
    "codex-native": ("read-only", "ask-for-approval", "approve-for-me", "full-access", "bypass"),
    "devin-native": ("normal", "accept-edits", "smart", "dangerous"),
    OPENCODE_NATIVE_HARNESS: ("default", "skip"),
}


def loosens_permission_mode(harness: str, current: str | None, requested: str) -> bool:
    """Whether *requested* lets the agent do more than *current*, or that can't be told."""
    modes = _MODES_STRICTEST_FIRST.get(harness, ())
    if current not in modes or requested not in modes:
        return True
    return modes.index(requested) > modes.index(current)


def strictest_permission_mode(harness: str) -> str | None:
    """The mode that lets *harness*'s agent do least, if it has modes."""
    return next(iter(_MODES_STRICTEST_FIRST.get(harness, ())), None)


def asks_for_everything(harness: str, mode: str) -> bool:
    """Whether *mode* is *harness*'s ordinary mode, where a person is asked."""
    return PERMISSION_MODE_CONCEPTS.get(harness, {}).get(mode) == "manual"


# What an agent may do without asking, least first. Approval-skipping and deny modes never
# carry over to a new agent; the most it starts with is "automatic".
_CARRIED_CONCEPTS = ("read-only", "manual", "edit-automatic", "automatic")


def successor_permission_mode(harness: str, modes: Sequence[tuple[str, str]]) -> str | None:
    """The mode an agent switched in for another starts in: never looser than any of *modes*.

    :param harness: The new agent's canonical harness, e.g. ``"codex-native"``.
    :param modes: ``(harness, mode)`` the room and its agent run in; an unknown mode counts
        as read-only. None known means a mode that asks for everything.
    :returns: A mode of *harness* that Neutral sets itself, or ``None`` when it has none at or
        below that, so the agent can't be started in the room's mode.
    """
    ceiling = len(_CARRIED_CONCEPTS) - 1 if modes else _CARRIED_CONCEPTS.index("manual")
    for known_harness, mode in modes:
        concept = PERMISSION_MODE_CONCEPTS.get(known_harness, {}).get(mode, "read-only")
        concept = {"deny": "read-only", "full-access": "automatic"}.get(concept, concept)
        ceiling = min(ceiling, _CARRIED_CONCEPTS.index(concept))
    best: tuple[int, str] | None = None
    for mode, concept in PERMISSION_MODE_CONCEPTS.get(harness, {}).items():
        rank = _CARRIED_CONCEPTS.index(concept) if concept in _CARRIED_CONCEPTS else None
        # A mode without launch args leaves it to the agent's own settings, which may be looser.
        set_here = bool(PERMISSION_LAUNCH_ARGS.get(harness, {}).get(mode)) or (
            harness == OPENCODE_NATIVE_HARNESS and mode == "default"
        )
        if rank is not None and rank <= ceiling and set_here and (best is None or rank > best[0]):
            best = (rank, mode)
    return best[1] if best else None
