"""Load-time aliases for state stored before the rename to Zof Neutral.

Stored bundles are content-addressed and never rewritten, so their old executor type
and policy handler paths are mapped in memory as they load. OS keychain entries
saved under the old service name are read as a fallback.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

LEGACY_EXECUTOR_TYPE = "omnigent"
LEGACY_MODULE_PREFIX = "omnigent."
LEGACY_KEYRING_SERVICE = LEGACY_EXECUTOR_TYPE

_EXECUTOR_TYPE = "zof-neutral"
_MODULE_PREFIX = "zof_neutral."

_logger = logging.getLogger(__name__)
_mapped: ContextVar[list[str] | None] = ContextVar("legacy_names_mapped", default=None)


def _record(old: str) -> None:
    seen = _mapped.get()
    if seen is not None:
        seen.append(old)


def executor_type(value: str) -> str:
    """Return the current executor type for *value*, mapping the pre-rename one."""
    if value == LEGACY_EXECUTOR_TYPE:
        _record(value)
        return _EXECUTOR_TYPE
    return value


# Old module path -> new module path for modules moved inside ``zof_neutral``; the layout
# grouping PRs fill it so stored dotted paths keep loading.
MOVED_MODULES: dict[str, str] = {}


def module_path(path: str) -> str:
    """Return *path* with a pre-rename prefix and any moved module mapped to its home."""
    if path.startswith(LEGACY_MODULE_PREFIX):
        _record(path)
        path = _MODULE_PREFIX + path[len(LEGACY_MODULE_PREFIX) :]
    for old in sorted(MOVED_MODULES, key=len, reverse=True):
        if path == old or path.startswith((old + ".", old + ":")):
            _record(path)
            return MOVED_MODULES[old] + path[len(old) :]
    return path


@contextmanager
def loading_bundle(root: Path) -> Iterator[None]:
    """Log one info line when the bundle at *root* needed any legacy name mapped."""
    token = _mapped.set([])
    try:
        yield
        seen = _mapped.get() or []
        if seen:
            _logger.info(
                "Agent bundle %s uses %d pre-rename name(s); mapped them for this load",
                root,
                len(seen),
            )
    finally:
        _mapped.reset(token)
