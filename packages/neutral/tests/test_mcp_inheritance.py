"""User config resolution for strict MCP inheritance."""

import pytest
import yaml

from zof_neutral.tools import mcp_inheritance
from zof_neutral.tools.mcp_inheritance import McpInheritance, resolve_mcp_inheritance


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG_HOME", str(tmp_path / "user"))
    monkeypatch.setattr(mcp_inheritance, "_warned", set())
    (tmp_path / "user").mkdir()
    return tmp_path / "user"


def test_missing_config_inherits_everything():
    inheritance = resolve_mcp_inheritance("claude-native")
    assert inheritance == McpInheritance()
    assert inheritance.allows("anything")


def test_global_setting_applies_to_every_launch_executor():
    cfg = {"mcp": {"inherit": False, "allow": ["docs", "zof-neutral"]}}
    for executor in ("claude-native", "claude-sdk", "codex-native", "codex"):
        inheritance = resolve_mcp_inheritance(executor, cfg)
        assert inheritance == McpInheritance(False, frozenset({"docs", "zof-neutral"}))
        assert inheritance.allowed_names() == ("zof-neutral", "docs")
        assert inheritance.allows("zof-neutral") and inheritance.allows("docs")
        assert not inheritance.allows("mail")


def test_harness_entry_overrides_global_fields_and_canonicalizes_aliases():
    cfg = {
        "mcp": {"inherit": False, "allow": ["docs"]},
        "harness": {
            "default": "codex",
            "claude-native": {"args": ["--verbose"], "mcp": {"inherit": True}},
            # ``claude`` is the alias for claude-sdk, as for harness args.
            "claude": {"mcp": {"allow": ["search"]}},
            "codex-native": {"mcp": {"allow": []}},
        },
    }
    assert resolve_mcp_inheritance("claude-native", cfg).inherit
    assert resolve_mcp_inheritance("claude-sdk", cfg) == McpInheritance(
        False, frozenset({"search"})
    )
    assert resolve_mcp_inheritance("codex-native", cfg) == McpInheritance(False, frozenset())
    assert resolve_mcp_inheritance("codex", cfg) == McpInheritance(False, frozenset({"docs"}))
    strict_only_here = {"harness": {"codex": {"mcp": {"inherit": False}}}}
    assert not resolve_mcp_inheritance("codex", strict_only_here).inherit
    assert resolve_mcp_inheritance("codex-native", strict_only_here).inherit


@pytest.mark.parametrize(
    "cfg,inherit,allow,warning",
    [
        ({"mcp": "strict"}, True, [], "config `mcp` must be a mapping"),
        ({"mcp": {"inherit": "false"}}, True, [], "config `mcp.inherit` must be true or false"),
        (
            {"mcp": {"inherit": False, "allow": "docs"}},
            False,
            [],
            "config `mcp.allow` must be a list",
        ),
        (
            {"mcp": {"inherit": False, "allow": ["docs", 1]}},
            False,
            [],
            "config `mcp.allow` must be a list",
        ),
        (
            {"harness": {"codex": {"mcp": ["x"]}}},
            True,
            [],
            "config `harness.codex.mcp` must be a mapping",
        ),
        (
            {"mcp": {"inherit": False, "allow": ["docs"]}, "harness": {"codex": {"mcp": ["x"]}}},
            False,
            ["docs"],
            "config `harness.codex.mcp` must be a mapping",
        ),
        (
            {
                "mcp": {"inherit": False, "allow": ["docs"]},
                "harness": {"codex": {"mcp": {"inherit": "true"}}},
            },
            False,
            ["docs"],
            "config `harness.codex.mcp.inherit` must be true or false",
        ),
        (
            {
                "mcp": {"inherit": False, "allow": ["docs"]},
                "harness": {"codex": {"mcp": {"allow": "extra"}}},
            },
            False,
            ["docs"],
            "config `harness.codex.mcp.allow` must be a list",
        ),
    ],
)
def test_malformed_fields_warn_once_and_are_ignored(cfg, inherit, allow, warning, caplog):
    for _ in range(2):
        inheritance = resolve_mcp_inheritance("codex", cfg)
    assert inheritance == McpInheritance(inherit, frozenset(allow))
    assert caplog.text.count(warning) == 1


def test_reads_user_config_and_ignores_project_config(config_home, tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".zof-neutral").mkdir(parents=True)
    (project / ".zof-neutral/config.yaml").write_text(
        yaml.safe_dump(
            {"mcp": {"inherit": False}, "harness": {"codex": {"mcp": {"inherit": False}}}}
        )
    )
    monkeypatch.chdir(project)
    assert resolve_mcp_inheritance("codex").inherit
    (config_home / "config.yaml").write_text(
        yaml.safe_dump({"mcp": {"inherit": False, "allow": ["docs"]}})
    )
    assert resolve_mcp_inheritance("codex") == McpInheritance(False, frozenset({"docs"}))
    (project / ".zof-neutral/config.yaml").write_text(
        yaml.safe_dump(
            {
                "mcp": {"inherit": True, "allow": ["project-only"]},
                "harness": {"codex": {"mcp": {"inherit": True, "allow": ["extra"]}}},
            }
        )
    )
    assert resolve_mcp_inheritance("codex") == McpInheritance(False, frozenset({"docs"}))


@pytest.mark.parametrize("failure", ["malformed", "not-a-mapping", "permission"])
def test_unreadable_user_config_warns_once_and_inherits(config_home, caplog, monkeypatch, failure):
    path = config_home / "config.yaml"
    contents = {"malformed": "mcp: [unclosed\n", "not-a-mapping": "- mcp: {inherit: false}\n"}
    path.write_text(contents.get(failure, "mcp: {inherit: false}\n"))
    if failure == "permission":
        # Raised directly so the case also holds when tests run as root.
        def load_global_config():
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr("zof_neutral.config.load_global_config", load_global_config)
    for _ in range(2):
        assert resolve_mcp_inheritance("claude-sdk").inherit
    warnings = [
        record for record in caplog.records if "cannot read MCP inheritance" in record.getMessage()
    ]
    assert len(warnings) == 1
