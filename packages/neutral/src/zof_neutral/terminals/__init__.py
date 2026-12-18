"""Per-AP-process tmux terminal subsystem.

Hosts the :class:`TerminalRegistry`, the conversation-scoped registry
of live ``inner.terminal.TerminalInstance`` objects backing the
``sys_terminal_*`` tool family.

See ``designs/ZOF_NEUTRAL_TERMINAL_BRIDGE.md`` for the design and the
:class:`TerminalInstance` documentation in
:mod:`zof_neutral.inner.terminal` for the underlying tmux machinery.
"""

from zof_neutral.terminals.registry import TerminalListEntry, TerminalRegistry

__all__ = [
    "TerminalListEntry",
    "TerminalRegistry",
]
