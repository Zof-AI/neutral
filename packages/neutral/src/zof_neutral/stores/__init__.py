"""Abstract store interfaces shared across runtime and server layers."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from zof_neutral.stores.agent_store import AgentStore
    from zof_neutral.stores.artifact_store import ArtifactStore
    from zof_neutral.stores.conversation_store import ConversationStore
    from zof_neutral.stores.file_store import FileStore
    from zof_neutral.stores.permission_store import PermissionStore
    from zof_neutral.stores.project_store import ProjectStore
    from zof_neutral.stores.scheduled_task_store import ScheduledTaskStore

# Lazy because the stores import zof_neutral.stores.entities, which imports this package first.
_LAZY_EXPORTS = {
    "AgentStore": "zof_neutral.stores.agent_store",
    "ArtifactStore": "zof_neutral.stores.artifact_store",
    "ConversationStore": "zof_neutral.stores.conversation_store",
    "FileStore": "zof_neutral.stores.file_store",
    "PermissionStore": "zof_neutral.stores.permission_store",
    "ProjectStore": "zof_neutral.stores.project_store",
    "ScheduledTaskStore": "zof_neutral.stores.scheduled_task_store",
}


def __getattr__(name: str) -> Any:
    if name not in _LAZY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(_LAZY_EXPORTS[name]), name)
    globals()[name] = value
    return value


__all__ = [
    "AgentStore",
    "ArtifactStore",
    "ConversationStore",
    "FileStore",
    "PermissionStore",
    "ProjectStore",
    "ScheduledTaskStore",
]
