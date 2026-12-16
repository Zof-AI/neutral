"""Agent bundles stored before the rename to Zof Neutral still load."""

import logging
from pathlib import Path

import pytest

from zof_neutral.policies.function import resolve_function_policy
from zof_neutral.spec.legacy_names import LEGACY_EXECUTOR_TYPE
from zof_neutral.spec.parser import parse
from zof_neutral.spec.types import FunctionPolicySpec
from zof_neutral.spec.validator import validate

# The proactive bundle's config.yaml from b1ccdd0, with the old name as a placeholder.
_TEMPLATE = Path(__file__).parent / "fixtures" / "pre_rename_proactive_config.yaml.template"


def _write_pre_rename_bundle(root: Path) -> Path:
    text = _TEMPLATE.read_text(encoding="utf-8").replace("{PRE_RENAME}", LEGACY_EXECUTOR_TYPE)
    root.mkdir()
    (root / "config.yaml").write_text(text, encoding="utf-8")
    return root


def test_a_pre_rename_bundle_parses_validates_and_resolves_its_handlers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _write_pre_rename_bundle(tmp_path / "proactive")
    assert f"type: {LEGACY_EXECUTOR_TYPE}" in (root / "config.yaml").read_text()

    with caplog.at_level(logging.INFO, logger="zof_neutral.spec.legacy_names"):
        spec = parse(root)

    assert spec.executor.type == "zof-neutral"
    assert validate(spec).errors == []
    assert spec.guardrails is not None
    function_policies = [
        p for p in spec.guardrails.policies or [] if isinstance(p, FunctionPolicySpec)
    ]
    assert function_policies
    for policy in function_policies:
        assert policy.function.path.startswith("zof_neutral.")
        assert resolve_function_policy(policy) is not None
    mapped = [r for r in caplog.records if r.name == "zof_neutral.spec.legacy_names"]
    assert len(mapped) == 1
    assert (root / "config.yaml").read_text().count(LEGACY_EXECUTOR_TYPE) >= 5  # never rewritten


def test_a_current_bundle_logs_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    root = tmp_path / "current"
    root.mkdir()
    text = _TEMPLATE.read_text(encoding="utf-8")
    text = text.replace("type: {PRE_RENAME}", "type: zof-neutral").replace(
        "{PRE_RENAME}.", "zof_neutral."
    )
    (root / "config.yaml").write_text(text, encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="zof_neutral.spec.legacy_names"):
        spec = parse(root)

    assert spec.executor.type == "zof-neutral"
    assert not [r for r in caplog.records if r.name == "zof_neutral.spec.legacy_names"]
