"""The stores package holds the entities its stores import, so it must load none of them itself."""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

from zof_neutral import stores


@pytest.mark.parametrize("first", ["zof_neutral.stores", "zof_neutral.stores.entities"])
def test_the_package_and_its_entities_load_no_store(first: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, {first}\n"
            "loaded = sorted(m for m in sys.modules"
            " if m.startswith('zof_neutral.stores.') and m.split('.')[2].endswith('_store'))\n"
            "assert not loaded, loaded\n",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_every_public_name_is_the_one_its_store_defines() -> None:
    for name in stores.__all__:
        value = getattr(stores, name)
        assert value is getattr(importlib.import_module(value.__module__), name)
        assert value.__module__.startswith("zof_neutral.stores.")


def test_an_unknown_name_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_store"):
        _ = stores.no_such_store
