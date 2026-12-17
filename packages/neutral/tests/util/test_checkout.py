"""Finding the checkout root by marker files, so code survives the repository layout move."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import zof_neutral.update_check as update_check
from tests._helpers.repo_paths import PACKAGE_ROOT, REPO_ROOT
from zof_neutral import cli_sandbox, harness_plugins
from zof_neutral.inner import loader
from zof_neutral.onboarding.sandboxes import registry
from zof_neutral.spec import legacy_names
from zof_neutral.util import checkout
from zof_neutral.util.checkout import checkout_path, find_checkout_root, source_checkout_root

_OLD_PACKAGE = ("zof_neutral",)
_NEW_PACKAGE = ("packages", "neutral", "src", "zof_neutral")

_DEV_SCRIPTS = (
    "scripts/dev/benchmarks/ui/run.py",
    "scripts/dev/benchmarks/zof_neutral/environment.py",
    "scripts/dev/benchmarks/zof_neutral/run.py",
    "scripts/dev/benchmarks/zof_neutral/seed.py",
    "scripts/dev/feature.py",
    "scripts/dev/lint/lint_plane_imports.py",
    "scripts/dev/lint/lint_pnpm_override_consistency.py",
    "scripts/dev/lint/lint_young_dependency_floor.py",
    "scripts/dev/loadtest/run.py",
    "scripts/dev/repro.py",
    "scripts/dev/repro_env/execution.py",
    "scripts/dev/resolve.py",
)


def _checkout(root: Path, package: tuple[str, ...], *, git: bool = True) -> Path:
    """Build a minimal checkout under *root* and return its package dir."""
    root.mkdir(parents=True, exist_ok=True)
    if git:
        (root / ".git").mkdir()
    (root / "NOTICE").write_text("notice\n")
    (root / "pnpm-workspace.yaml").write_text("packages: []\n")
    package_dir = root.joinpath(*package)
    package_dir.mkdir(parents=True)
    (package_dir / "update_check.py").write_text("")
    return package_dir


def test_finds_root_old_layout(tmp_path: Path) -> None:
    package_dir = _checkout(tmp_path / "repo", _OLD_PACKAGE)
    assert find_checkout_root(package_dir / "update_check.py") == tmp_path / "repo"


def test_finds_root_new_layout(tmp_path: Path) -> None:
    package_dir = _checkout(tmp_path / "repo", _NEW_PACKAGE)
    assert find_checkout_root(package_dir / "update_check.py") == tmp_path / "repo"


def test_none_without_git(tmp_path: Path) -> None:
    site_packages = tmp_path / "lib" / "python3.12" / "site-packages"
    package_dir = _checkout(site_packages, _OLD_PACKAGE, git=False)
    assert find_checkout_root(package_dir / "update_check.py") is None


def test_an_unpacked_source_archive_counts_only_when_git_is_not_needed(tmp_path: Path) -> None:
    package_dir = _checkout(tmp_path / "repo", _OLD_PACKAGE, git=False)
    assert source_checkout_root(package_dir) is None
    assert source_checkout_root(package_dir, needs_git=False) == tmp_path / "repo"


def test_commands_that_never_needed_git_work_from_a_source_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral import cli, cli_sandbox

    package_dir = _checkout(tmp_path / "repo", _OLD_PACKAGE, git=False)
    script = tmp_path / "repo" / "scripts" / "uninstall_oss.sh"
    script.parent.mkdir()
    script.touch()
    (tmp_path / "repo" / "sdks" / "python-client").mkdir(parents=True)
    monkeypatch.setattr(checkout.zof_neutral, "__file__", str(package_dir / "__init__.py"))
    monkeypatch.chdir(tmp_path)

    assert cli._uninstall_script_path() == script
    assert cli_sandbox._zof_neutral_repo_root() == tmp_path / "repo"


def test_finds_this_checkout() -> None:
    assert find_checkout_root() == REPO_ROOT
    assert (REPO_ROOT / "NOTICE").is_file()
    assert (PACKAGE_ROOT / "zof_neutral" / "util" / "checkout.py").is_file()


def test_checkout_path_prefers_new_layout(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    assert checkout_path("web", root=tmp_path) == tmp_path / "web"
    (tmp_path / "apps" / "web").mkdir(parents=True)
    assert checkout_path("web", root=tmp_path) == tmp_path / "apps" / "web"
    assert checkout_path("web", "public", root=tmp_path) == tmp_path / "apps" / "web" / "public"
    assert checkout_path("sdk-ui", root=tmp_path) is None


def test_checkout_path_rejects_unknown_part(tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        checkout_path("nope", root=tmp_path)


@pytest.mark.parametrize("package", [_OLD_PACKAGE, _NEW_PACKAGE], ids=["old", "new"])
def test_update_check_detects_dev_clone_both_layouts(
    tmp_path: Path, package: tuple[str, ...]
) -> None:
    package_dir = _checkout(tmp_path / "repo", package)
    assert update_check._find_repo_root(package_dir / "update_check.py") == tmp_path / "repo"


def test_update_check_ignores_checkout_that_does_not_hold_the_package(tmp_path: Path) -> None:
    # A wheel in a venv inside some other repo that happens to carry the markers.
    _checkout(tmp_path / "repo", ("app",))
    site = tmp_path / "repo" / ".venv" / "lib" / "site-packages" / "zof_neutral"
    site.mkdir(parents=True)
    assert update_check._find_repo_root(site / "update_check.py") is None


@pytest.mark.parametrize(
    ("sdk", "package"),
    [(("sdks", "python-client"), _OLD_PACKAGE), (("packages", "sdk-python"), _NEW_PACKAGE)],
    ids=["old", "new"],
)
def test_cli_sandbox_repo_root_both_layouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sdk: tuple[str, ...],
    package: tuple[str, ...],
) -> None:
    root = tmp_path / "repo"
    _checkout(root, package)
    root.joinpath(*sdk).mkdir(parents=True)
    work = root / "some" / "dir"
    work.mkdir(parents=True)
    monkeypatch.chdir(work)
    assert cli_sandbox._zof_neutral_repo_root() == root


@pytest.mark.parametrize(
    "package",
    [
        ("zof_neutral", "cli.py"),
        ("zof_neutral", "cli", "__init__.py"),
        ("packages", "neutral", "src", "zof_neutral", "cli.py"),
        ("packages", "neutral", "src", "zof_neutral", "cli", "__init__.py"),
    ],
    ids=["old-module", "old-package", "new-module", "new-package"],
)
def test_sdk_server_finds_root_both_layouts(tmp_path: Path, package: tuple[str, ...]) -> None:
    from zof_neutral_client._server import LocalServer

    root = tmp_path / "repo"
    cli_file = root.joinpath(*package)
    cli_file.parent.mkdir(parents=True)
    cli_file.write_text("")
    agent = root / "examples" / "agent.yaml"
    agent.parent.mkdir(parents=True)
    agent.write_text("")
    server = LocalServer.__new__(LocalServer)
    server._agent_path = str(agent)
    assert server._find_project_root() == str(root)


def test_alembic_ini_resolves_from_any_cwd(tmp_path: Path) -> None:
    ini = PACKAGE_ROOT / "zof_neutral" / "db" / "alembic.ini"
    alembic = Path(sys.executable).with_name("alembic")

    def heads(cwd: Path) -> str:
        result = subprocess.run(
            [str(alembic), "-c", str(ini), "heads"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    from_tmp = heads(tmp_path)
    assert from_tmp.endswith("(head)")
    assert from_tmp == heads(REPO_ROOT)


def _root_expressions(source: str) -> list[ast.expr]:
    """Return the expressions in a dev script that compute the checkout root."""
    found: list[ast.expr] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "find_checkout_root":
            found.append(node)
        elif isinstance(node, ast.Call) and ast.unparse(node.func) == "next":
            if "pnpm-workspace.yaml" in ast.unparse(node):
                found.append(node)
    return found


def _eval_root(expression: ast.expr, file: Path) -> Path:
    code = compile(ast.Expression(expression), str(file), "eval")
    namespace = {"Path": Path, "__file__": str(file), "find_checkout_root": find_checkout_root}
    result = eval(code, namespace)
    assert isinstance(result, Path)
    return result


@pytest.mark.parametrize("script", _DEV_SCRIPTS)
def test_dev_scripts_find_root_by_marker(tmp_path: Path, script: str) -> None:
    source_file = REPO_ROOT / script
    source = source_file.read_text(encoding="utf-8")
    assert "parents[" not in source
    assert ".parent.parent" not in source
    expressions = _root_expressions(source)
    assert expressions, f"{script} computes no checkout root by marker"

    deeper_root = tmp_path / "checkout"
    _checkout(deeper_root, ("pkg",))
    deeper_file = deeper_root / "scripts" / script
    deeper_file.parent.mkdir(parents=True)
    shutil.copyfile(source_file, deeper_file)
    for expression in expressions:
        assert _eval_root(expression, source_file) == REPO_ROOT
        assert _eval_root(expression, deeper_file) == deeper_root


def test_dev_clone_banner_says_uv_sync(capsys: pytest.CaptureFixture[str]) -> None:
    update_check._print_notice(3)
    banner = " ".join(capsys.readouterr().err.split())
    assert "git pull" in banner
    assert "uv sync --extra all --group dev" in banner
    assert "pip install -e ." in banner


def test_resolvers_use_module_path(monkeypatch: pytest.MonkeyPatch) -> None:
    for path in (
        "zof_neutral.util.checkout:find_checkout_root",
        "zof_neutral.util.checkout.find_checkout_root",
    ):
        assert registry._load_object(path) is find_checkout_root
        assert harness_plugins.load_object(path) is find_checkout_root
    assert loader._resolve_callable("zof_neutral.util.checkout.find_checkout_root") is (
        find_checkout_root
    )
    assert legacy_names.module_path("zof_neutral.old_mod") == "zof_neutral.old_mod"

    monkeypatch.setattr(
        legacy_names, "MOVED_MODULES", {"zof_neutral.old_mod": "zof_neutral.util.checkout"}
    )
    assert registry._load_object("zof_neutral.old_mod:find_checkout_root") is find_checkout_root
    assert harness_plugins.load_object("zof_neutral.old_mod.find_checkout_root") is (
        find_checkout_root
    )
    assert loader._resolve_callable("zof_neutral.old_mod.find_checkout_root") is (
        find_checkout_root
    )
    assert legacy_names.module_path("omnigent.old_mod") == "zof_neutral.util.checkout"
    assert legacy_names.module_path("zof_neutral.old_module") == "zof_neutral.old_module"


def test_moved_modules_longest_prefix_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        legacy_names,
        "MOVED_MODULES",
        {"zof_neutral.a": "zof_neutral.x", "zof_neutral.a.b": "zof_neutral.y"},
    )
    assert legacy_names.module_path("zof_neutral.a.b.c") == "zof_neutral.y.c"
    assert legacy_names.module_path("zof_neutral.a.c:K") == "zof_neutral.x.c:K"
    assert legacy_names.module_path("zof_neutral.a:K") == "zof_neutral.x:K"


def test_package_root_matches_import() -> None:
    import zof_neutral

    assert Path(zof_neutral.__file__).resolve().parent.parent == PACKAGE_ROOT
    assert os.path.samefile(
        checkout.__file__, PACKAGE_ROOT / "zof_neutral" / "util" / "checkout.py"
    )
