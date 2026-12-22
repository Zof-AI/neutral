"""Regression test for the zof_neutral.models.llms <-> zof_neutral.util.reasoning_effort cycle.

The eager top-level imports in ``packages/neutral/src/zof_neutral/models/llms/__init__.py`` created
a circular load when any caller imported ``zof_neutral.models.llms.errors``
during the load of ``zof_neutral.util.reasoning_effort`` (which happens on
every server-routes import via ``server/routes/sessions.py``).

The fix in ``packages/neutral/src/zof_neutral/models/llms/__init__.py`` switches to a
``__getattr__`` shim so ``Client`` and ``get_model_context_window``
are resolved lazily on first access. This test guards against
re-introducing the cycle by re-importing the affected modules
in a fresh interpreter-style namespace and asserting both the
short-form and long-form import paths work.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from types import ModuleType

import pytest


@pytest.fixture(autouse=True)
def _restore_purged_modules() -> Iterator[None]:
    """Put the original modules back, so later tests' patches reach the code that runs."""
    saved = dict(sys.modules)
    yield
    for name in [name for name in sys.modules if name not in saved]:
        del sys.modules[name]
    sys.modules.update(saved)
    # A fresh import also rebinds the parent package's attribute to the new module.
    for name, module in saved.items():
        parent, _, child = name.rpartition(".")
        package = saved.get(parent)
        current = getattr(package, child, None) if package is not None else None
        if isinstance(current, ModuleType) and current is not module:
            setattr(package, child, module)


def _purge(prefix: str) -> None:
    """Drop any already-loaded modules under ``prefix`` so a fresh
    ``import`` exercises the module-load order again."""
    for mod_name in list(sys.modules):
        if mod_name == prefix or mod_name.startswith(prefix + "."):
            sys.modules.pop(mod_name, None)


def test_sessions_routes_import_does_not_trigger_cycle() -> None:
    """The original failure shape: importing the server routes module
    triggered ``reasoning_effort`` -> ``llms.errors`` -> ``llms.__init__``
    -> ``llms.client`` -> ``reasoning_effort`` re-entry."""
    _purge("zof_neutral.models.llms")
    _purge("zof_neutral.util.reasoning_effort")
    _purge("zof_neutral.server.routes.sessions")
    importlib.import_module("zof_neutral.server.routes.sessions")


def test_short_form_import_still_works() -> None:
    """``from zof_neutral.models.llms import Client`` must keep working
    after the lazy-attribute switch."""
    _purge("zof_neutral.models.llms")
    from zof_neutral.models.llms import Client, get_model_context_window

    assert Client is not None
    assert callable(get_model_context_window)


def test_module_only_import_does_not_load_client() -> None:
    """Importing ``zof_neutral.models.llms`` by itself should NOT eagerly pull
    in ``client.py`` -- that's the whole point of the lazy shim."""
    _purge("zof_neutral.models.llms")
    importlib.import_module("zof_neutral.models.llms")
    assert "zof_neutral.models.llms.client" not in sys.modules, (
        "zof_neutral.models.llms.client was imported eagerly; lazy shim regressed"
    )


def test_unknown_attribute_raises_attribute_error() -> None:
    """The ``__getattr__`` shim should preserve normal AttributeError
    semantics for unknown names."""
    _purge("zof_neutral.models.llms")
    import zof_neutral.models.llms as llms_pkg

    try:
        llms_pkg.does_not_exist  # noqa: B018
    except AttributeError as e:
        assert "does_not_exist" in str(e)
    else:
        raise AssertionError("expected AttributeError")
