"""Old module paths that plugins, saved settings and older SDKs use must keep working until 1.0."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from zof_neutral._moved_modules import _USED_BY_COMMANDS, MOVED_MODULES

_OLD_PATHS = sorted(MOVED_MODULES)


def _python(code: str, *flags: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    return subprocess.run(
        [sys.executable, *flags, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )


@pytest.mark.parametrize("old", _OLD_PATHS)
def test_an_old_path_is_the_moved_module_whichever_is_imported_first(old: str) -> None:
    new = MOVED_MODULES[old]
    for first, second in ((old, new), (new, old)):
        result = _python(
            "import importlib, sys, warnings\n"
            "warnings.simplefilter('always')\n"
            "with warnings.catch_warnings(record=True) as seen:\n"
            f"    a = importlib.import_module({first!r})\n"
            f"    b = importlib.import_module({second!r})\n"
            f"assert a is b and a.__name__ == {new!r} and a.__spec__.name == {new!r}\n"
            f"warned = any({new!r} in str(w.message) and w.category is DeprecationWarning"
            " for w in seen)\n"
            f"assert warned is {old not in _USED_BY_COMMANDS}\n"
        )
        assert result.returncode == 0, result.stderr


def test_a_moved_package_never_loads_a_submodule_twice() -> None:
    packages = [old for old in _OLD_PATHS if old.count(".") >= 1]
    result = _python(
        "import importlib, importlib.util, pkgutil, warnings\n"
        "warnings.simplefilter('ignore')\n"
        "from zof_neutral._moved_modules import MOVED_MODULES\n"
        f"for old in {packages!r}:\n"
        "    spec = importlib.util.find_spec(MOVED_MODULES[old])\n"
        "    for found in pkgutil.iter_modules(spec.submodule_search_locations or []):\n"
        "        if found.name.startswith('__'): continue\n"
        "        new = importlib.import_module(f'{MOVED_MODULES[old]}.{found.name}')\n"
        "        assert importlib.import_module(f'{old}.{found.name}') is new, (old, found.name)\n"
    )
    assert result.returncode == 0, result.stderr


def test_every_stored_path_maps_to_a_module_that_exists() -> None:
    from importlib.util import find_spec

    from zof_neutral.spec import legacy_names

    for old, new in MOVED_MODULES.items():
        assert legacy_names.module_path(old) == new
        assert legacy_names.module_path(f"{old}:Thing") == f"{new}:Thing"
        assert find_spec(new) is not None, new


def test_an_unknown_path_still_fails_plainly() -> None:
    with pytest.raises(ModuleNotFoundError, match=r"zof_neutral\.never_existed"):
        __import__("zof_neutral.never_existed")
