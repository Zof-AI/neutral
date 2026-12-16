"""Empty Databricks Apps feature configuration remains deployable."""

from __future__ import annotations

import importlib.util
import sys
from argparse import Namespace
from types import ModuleType

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_ROOT = REPO_ROOT
_DEPLOY_PY = _ROOT / "deploy" / "databricks" / "deploy.py"


@pytest.fixture(scope="module")
def deploy_mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_databricks_deploy_features", _DEPLOY_PY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("features", "expected"),
    [
        ("", " "),
        ("   ", " "),
        ("usage_page,harness_install", "usage_page,harness_install"),
    ],
)
def test_bundle_vars_provide_a_valid_empty_feature_source(
    deploy_mod: ModuleType, features: str, expected: str
) -> None:
    args = Namespace(
        app_name="zof-neutral",
        lakebase_branch="projects/zof_neutral/branches/production",
        lakebase_database="projects/zof_neutral/branches/production/databases/databricks-postgres",
        volume_name="main.zof_neutral.artifacts",
        otel_table_schema="main.zof_neutral_logs",
        features=features,
    )

    values = deploy_mod._bundle_vars(args)

    assert values[-2:] == ["--var", f"features={expected}"]
