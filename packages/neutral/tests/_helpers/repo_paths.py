"""Checkout paths for tests, found by marker rather than by this file's depth."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from zof_neutral.util.checkout import find_checkout_root


def _repo_root() -> Path:
    root = find_checkout_root(Path(__file__))
    if root is None:
        raise RuntimeError(f"no checkout markers above {__file__}")
    return root


def _package_root() -> Path:
    spec = importlib.util.find_spec("zof_neutral")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("zof_neutral is not importable")
    return Path(next(iter(spec.submodule_search_locations))).resolve().parent


def _tests_parent() -> Path:
    spec = importlib.util.find_spec("tests")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("tests is not importable")
    return Path(next(iter(spec.submodule_search_locations))).resolve().parent


REPO_ROOT: Path = _repo_root()
PACKAGE_ROOT: Path = _package_root()
TESTS_PARENT: Path = _tests_parent()
