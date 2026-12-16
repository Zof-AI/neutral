"""Plugins, SDKs, deploy images and docs import these names, so each must keep loading."""

from __future__ import annotations

import importlib
import importlib.util
import json
import warnings
from pathlib import Path

import pytest

from zof_neutral._moved_modules import current_path

_PUBLIC: dict[str, list[str]] = json.loads(
    (Path(__file__).parent / "data" / "public_paths.json").read_text()
)


@pytest.mark.parametrize("module", sorted(_PUBLIC))
def test_a_public_module_keeps_its_names(module: str) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        loaded = importlib.import_module(module)
    assert loaded.__name__ == (current_path(module) or module)
    # ``from package import submodule`` works without the package loading it first.
    missing = [
        name
        for name in _PUBLIC[module]
        if not hasattr(loaded, name)
        and importlib.util.find_spec(f"{loaded.__name__}.{name}") is None
    ]
    assert not missing
