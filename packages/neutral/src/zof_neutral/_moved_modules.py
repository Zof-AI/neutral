"""Old module paths that still import, so plugins and saved settings keep working until 1.0."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from types import ModuleType

# Written by scripts/restructure/group.py.
MOVED_MODULES: dict[str, str] = {
    "zof_neutral._platform": "zof_neutral.util.platform",
    "zof_neutral._startup_events": "zof_neutral.telemetry._startup_events",
    "zof_neutral._startup_profile": "zof_neutral.telemetry._startup_profile",
    "zof_neutral.client_tools": "zof_neutral.tools.client",
    "zof_neutral.crash_handler": "zof_neutral.telemetry.crash_handler",
    "zof_neutral.crash_ui": "zof_neutral.telemetry.crash_ui",
    "zof_neutral.databricks_ai_gateway": "zof_neutral.models.databricks_ai_gateway",
    "zof_neutral.debug_logging": "zof_neutral.telemetry.debug_logging",
    "zof_neutral.diagnostics": "zof_neutral.telemetry.diagnostics",
    "zof_neutral.entities": "zof_neutral.stores.entities",
    "zof_neutral.gateway_inference": "zof_neutral.models.gateway_inference",
    "zof_neutral.inference_config": "zof_neutral.models.inference_config",
    "zof_neutral.llms": "zof_neutral.models.llms",
    "zof_neutral.mcp_disabled_servers": "zof_neutral.tools.mcp_disabled_servers",
    "zof_neutral.mcp_inheritance": "zof_neutral.tools.mcp_inheritance",
    "zof_neutral.mcp_selection": "zof_neutral.stores.mcp_selection",
    "zof_neutral.preference_sync": "zof_neutral.stores.preference_sync",
    "zof_neutral.preferences": "zof_neutral.stores.preferences",
    "zof_neutral.process_logging": "zof_neutral.telemetry.process_logging",
    "zof_neutral.spaces": "zof_neutral.workspace.spaces",
    "zof_neutral.workspace_content_search": "zof_neutral.workspace.content_search",
    "zof_neutral.workspace_file_search": "zof_neutral.workspace.file_search",
    "zof_neutral.workspace_fs": "zof_neutral.workspace.fs",
}


# --- finder

# Commands name these, not people: a saved Git credential helper, and the check an older version's
# upgrade runs. A warning there would only print on every Git call.
_USED_BY_COMMANDS = frozenset({"zof_neutral.git_credential_github", "zof_neutral.update_check"})


def current_path(path: str) -> str | None:
    """Return where the module *path* names lives now, or None if it didn't move."""
    head = path
    while head:
        if head in MOVED_MODULES:
            return MOVED_MODULES[head] + path[len(head) :]
        head = head.rpartition(".")[0]
    return None


class _MovedModuleLoader:
    def __init__(self, target: str) -> None:
        self._target = target
        self._spec: ModuleSpec | None = None

    def create_module(self, _spec: ModuleSpec) -> ModuleType:
        module = importlib.import_module(self._target)
        self._spec = module.__spec__
        return module

    def exec_module(self, module: ModuleType) -> None:
        # The import system pointed __spec__ at the old name; both names share one module.
        module.__spec__ = self._spec

    def get_code(self, _fullname: str) -> object:
        """Let ``python -m <old path>`` run the moved module."""
        from importlib.util import find_spec

        spec = find_spec(self._target)
        assert spec is not None and spec.loader is not None
        return spec.loader.get_code(self._target)  # type: ignore[attr-defined]


class _MovedModuleFinder:
    """Comes first: a moved package's submodules would otherwise load twice, once per name."""

    @staticmethod
    def find_spec(
        fullname: str, _path: Sequence[str] | None = None, _target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if not fullname.startswith("zof_neutral."):
            return None
        target = current_path(fullname)
        if target is None:
            return None
        # Imported here: every hook process loads this module, and few use an old path.
        import warnings
        from importlib.util import find_spec

        if find_spec(target) is None:
            return None
        if fullname not in _USED_BY_COMMANDS:
            warnings.warn(
                f"{fullname} moved to {target}; the old path works until 1.0",
                DeprecationWarning,
                stacklevel=2,
            )
        return ModuleSpec(fullname, _MovedModuleLoader(target))  # type: ignore[arg-type]


def install() -> None:
    """Serve old paths from now on. Safe to call again."""
    if MOVED_MODULES and _MovedModuleFinder not in sys.meta_path:
        sys.meta_path.insert(0, _MovedModuleFinder)  # type: ignore[arg-type]
