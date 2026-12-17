"""Usage telemetry for the Zof Neutral server.

This package provides fire-and-forget product analytics.  Import the
top-level helpers rather than reaching into submodules directly:

    from zof_neutral.telemetry import emit, is_disabled

The :func:`emit` function accepts any event dataclass defined in
:mod:`zof_neutral.telemetry.events`.
"""

from __future__ import annotations

from zof_neutral.telemetry.client import emit, init_client, is_disabled

__all__ = [
    "emit",
    "init_client",
    "is_disabled",
]
