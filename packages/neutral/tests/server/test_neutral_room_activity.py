from __future__ import annotations

import pytest

from zof_neutral.server.neutral_room_activity import activity_line, fold_paths


def test_edit_names_the_file() -> None:
    line = activity_line("Edit", {"file_path": "web/src/checkout/a.ts"}, "claude-native")
    assert line == "editing web/src/checkout/a.ts"


def test_bash_running_tests() -> None:
    assert activity_line("Bash", {"command": "pytest -q"}, "claude-native") == "running tests"


def test_bash_other_command_hides_the_command() -> None:
    line = activity_line("Bash", {"command": "curl -H 'Authorization: x'"}, "claude-native")
    assert line == "running a command"


def test_apply_patch_names_the_first_path() -> None:
    arguments = {
        "changes": [
            {"path": "api/orders.py", "kind": {"type": "update"}, "diff": "-a\n+secret"},
            {"path": "api/other.py", "kind": {"type": "add"}},
        ]
    }
    assert activity_line("apply_patch", arguments, "codex-native") == "editing api/orders.py"


def test_unknown_tool_is_generic() -> None:
    assert activity_line("unknown_tool", {}, "claude-native") == "working"


def test_fold_paths_groups_a_folder() -> None:
    paths = ["web/src/checkout/a.ts", "web/src/checkout/b.ts", "api/x.py"]
    assert fold_paths(paths) == ["web/src/checkout/*", "api/x.py"]


@pytest.mark.parametrize(
    "command",
    [
        "curl -H 'Authorization: Bearer tok-123' https://example.test",
        "pytest -q --token=tok-123",
        ["bash", "-lc", "echo tok-123"],
        "export KEY=tok-123 && make build",
    ],
)
def test_command_text_never_appears(command: object) -> None:
    for tool in ("Bash", "shell", "Shell", "sys_os_shell", "bash"):
        line = activity_line(tool, {"command": command, "description": "tok-123"}, "x")
        assert "tok-123" not in line
        assert "curl" not in line and "echo" not in line and "export" not in line
        assert line in {"running tests", "running a command"}


def test_other_argument_values_never_appear() -> None:
    line = activity_line(
        "Edit",
        {"file_path": "a.py", "old_string": "tok-123", "new_string": "tok-456"},
        "claude-native",
    )
    assert line == "editing a.py"


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("Edit", {}),
        ("Edit", {"file_path": 7}),
        ("Edit", {"file_path": ""}),
        ("Edit", {"file_path": "a\nb"}),
        ("Edit", {"file_path": "x" * 400}),
        ("Edit", None),
        ("Edit", "not a dict"),
        ("apply_patch", {"changes": "nope"}),
        ("apply_patch", {"changes": [None, {"path": 3}]}),
        ("Read", {"file_path": ["a.py"]}),
    ],
)
def test_odd_arguments_give_a_generic_line(tool: str, arguments: object) -> None:
    line = activity_line(tool, arguments, "claude-native")
    assert line in {"editing a file", "reading a file"}


@pytest.mark.parametrize("tool", [None, 3, "", "MadeUpTool"])
def test_odd_tool_names_are_generic(tool: object) -> None:
    assert activity_line(tool, {"file_path": "a.py"}, None) == "working"


def test_read_and_search() -> None:
    assert activity_line("Read", {"file_path": "a.py"}, "claude-native") == "reading a.py"
    assert activity_line("Grep", {"pattern": "tok-123"}, "claude-native") == "searching the code"


def test_line_is_short() -> None:
    line = activity_line("Edit", {"file_path": "d/" * 100 + "f.py"}, "claude-native")
    assert len(line) < 256


def test_fold_paths_at_most_three() -> None:
    paths = [f"{top}/sub/{name}.py" for top in "abcdef" for name in ("x", "y")]
    folded = fold_paths(paths)
    # The last glob covers whatever didn't fit, so no path is silently dropped.
    assert folded == ["a/**", "b/**", "**"]


def test_fold_paths_folds_to_top_folders_when_needed() -> None:
    paths = ["web/a/1.ts", "web/b/2.ts", "web/c/3.ts", "api/d.py"]
    assert fold_paths(paths) == ["web/**", "api/d.py"]


def test_fold_paths_ignores_junk_and_duplicates() -> None:
    assert fold_paths(["a.py", "a.py", None, 3, "", "b.py"]) == ["*"]
    assert fold_paths([]) == []
    assert fold_paths(None) == []  # type: ignore[arg-type]  # callers may pass bad data
    assert fold_paths(["only.py"]) == ["only.py"]


ROOT = "/home/dev/work/shop"


@pytest.mark.parametrize("tool", ["Edit", "Read", "Write"])
def test_absolute_path_inside_the_workspace_shows_relative(tool: str) -> None:
    line = activity_line(
        tool, {"file_path": f"{ROOT}/web/a.ts"}, "claude-native", workspace_root=ROOT
    )
    assert line.endswith(" web/a.ts")
    assert "/home" not in line


@pytest.mark.parametrize(
    "path",
    [
        "/home/dev/.env",
        "/home/dev/work/shop-other/a.ts",
        "~/notes.md",
        "../outside.py",
        "web/../../etc/passwd",
        ROOT,
    ],
)
def test_paths_outside_the_workspace_never_show(path: str) -> None:
    for root in (ROOT, None):
        line = activity_line("Edit", {"file_path": path}, "claude-native", workspace_root=root)
        assert line == "editing a file"


def test_absolute_path_without_a_root_never_shows() -> None:
    assert activity_line("Read", {"file_path": "/Users/dev/x.py"}, "claude-native") == (
        "reading a file"
    )


def test_fold_paths_on_absolute_input() -> None:
    paths = [f"{ROOT}/web/a.ts", f"{ROOT}/web/b.ts", "/home/dev/.env", f"{ROOT}/api/x.py"]
    assert fold_paths(paths, workspace_root=ROOT) == ["web/*", "api/x.py"]
    assert fold_paths(paths) == []


def test_a_mapping_that_raises_gives_the_generic_line() -> None:
    class Broken(dict):  # type: ignore[type-arg]  # a hostile mapping for the test
        def get(self, *args: object, **kwargs: object) -> object:
            raise RuntimeError("boom")

        def __contains__(self, key: object) -> bool:
            raise RuntimeError("boom")

    assert activity_line("Edit", Broken(), "claude-native") == "working"
    assert activity_line("Bash", Broken(), "claude-native") == "working"


WIN_ROOT = "C:\\Users\\dev\\work\\shop"


@pytest.mark.parametrize(
    "path",
    [
        "C:\\Users\\dev\\.env",
        "C:/Users/dev/.env",
        "\\\\server\\share\\dev\\x.py",
        "a\\..\\..\\etc\\passwd",
        "C:\\Users\\dev\\work\\shop-other\\a.py",
        "D:\\work\\shop\\a.py",
    ],
)
def test_windows_paths_outside_the_workspace_never_show(path: str) -> None:
    for root in (WIN_ROOT, None, ROOT):
        line = activity_line("Edit", {"file_path": path}, "codex-native", workspace_root=root)
        assert line == "editing a file"
    assert fold_paths([path], workspace_root=WIN_ROOT) == []


def test_windows_path_inside_the_workspace_shows_relative() -> None:
    path = f"{WIN_ROOT}\\web\\a.ts"
    line = activity_line("Edit", {"file_path": path}, "codex-native", workspace_root=WIN_ROOT)
    assert line == "editing web/a.ts"
    assert activity_line("Edit", {"file_path": "web\\b.ts"}, "codex-native") == "editing web/b.ts"
