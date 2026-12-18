"""Tests for ``scripts/restructure/move_map.py`` (the layout move map and its checks)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_REPO_ROOT = REPO_ROOT
_SCRIPT = _REPO_ROOT / "scripts" / "restructure" / "move_map.py"
_REBASE = _REPO_ROOT / "scripts" / "restructure" / "rebase_onto_new_layout.sh"

_RULES = textwrap.dedent(
    """
    [[rule]]
    from = "zof_neutral/**"
    to = "packages/neutral/src/zof_neutral/**"

    [[rule]]
    from = "tests/**"
    to = "packages/neutral/tests/**"

    [[rule]]
    from = "web/electron/**"
    to = "apps/desktop/**"

    [[rule]]
    from = "web/**"
    to = "apps/web/**"

    [[rule]]
    from = "dev/**"
    to = "scripts/dev/**"

    [[rule]]
    from = "examples/**"
    keep = true

    [[rule]]
    from = "*"
    keep = true
    """
)


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout


def _make_repo(root: Path, files: dict[str, str], symlinks: dict[str, str] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    for rel, target in (symlinks or {}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, p)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _run(
    repo: Path, *args: str, rules: str | None = _RULES, refs: str | None = None
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(_SCRIPT), "--repo", str(repo)]
    if rules is not None:
        rules_path = repo.parent / f"{repo.name}-rules.toml"
        rules_path.write_text(rules)
        cmd += ["--rules", str(rules_path)]
    if refs is not None:
        refs_path = repo.parent / f"{repo.name}-refs.toml"
        refs_path.write_text(refs)
        cmd += ["--refs", str(refs_path)]
    return subprocess.run([*cmd, *args], capture_output=True, text=True)


_BASE_FILES = {
    "README.md": "hi\n",
    "zof_neutral/__init__.py": "",
    "zof_neutral/cli_auth.py": "x = 1\n",
    "tests/test_a.py": "",
    "web/src/hooks/a.ts": 'import "../../electron/x.mjs";\n',
    "web/electron/x.mjs": "export {};\n",
    "dev/lint/__init__.py": "",
    "dev/__init__.py": "",
    "examples/polly/agent.yaml": "name: polly\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make_repo(
        tmp_path / "repo",
        _BASE_FILES,
        symlinks={"zof_neutral/resources/examples/polly": "../../../examples/polly"},
    )


def test_every_tracked_file_maps_once() -> None:
    if (_REPO_ROOT / "packages" / "neutral").is_dir():
        pytest.skip("the checkout already uses the new layout")
    result = _run(_REPO_ROOT, "check", "--tree", "HEAD", rules=None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert " 0 unmapped, 0 collisions" in result.stdout


def test_unmapped_file_fails(repo: Path) -> None:
    (repo / "newdir").mkdir()
    (repo / "newdir" / "x.py").write_text("")
    _git(repo, "add", "newdir/x.py")
    _git(repo, "commit", "-q", "-m", "new dir")
    result = _run(repo, "check", "--tree", "HEAD")
    assert result.returncode == 1
    assert "newdir/x.py" in result.stdout


def test_destination_collision_fails(repo: Path) -> None:
    rules = _RULES + textwrap.dedent(
        """
        [[rule]]
        from = "never/**"
        to = "x/**"
        """
    )
    rules = rules.replace(
        '[[rule]]\nfrom = "web/electron/**"\nto = "apps/desktop/**"',
        '[[rule]]\nfrom = "web/electron/**"\nto = "apps/web/**"',
    )
    (repo / "web" / "x.mjs").write_text("")
    _git(repo, "add", "web/x.mjs")
    _git(repo, "commit", "-q", "-m", "clash")
    result = _run(repo, "check", "--tree", "HEAD", rules=rules)
    assert result.returncode == 1
    assert "apps/web/x.mjs" in result.stdout
    assert "never/**" in result.stdout  # a rule that matches nothing is reported too


def test_plan_lists_every_file(repo: Path) -> None:
    result = _run(repo, "plan", "--tree", "HEAD")
    assert result.returncode == 0, result.stderr
    rows = dict(line.split("\t")[:2] for line in result.stdout.splitlines())
    assert rows["web/electron/x.mjs"] == "apps/desktop/x.mjs"
    assert rows["web/src/hooks/a.ts"] == "apps/web/src/hooks/a.ts"
    assert rows["README.md"] == "README.md"


def test_symlink_retargeted(repo: Path) -> None:
    result = _run(repo, "plan", "--tree", "HEAD")
    line = next(
        row
        for row in result.stdout.splitlines()
        if row.startswith("zof_neutral/resources/examples/polly\t")
    )
    assert line.split("\t") == [
        "zof_neutral/resources/examples/polly",
        "packages/neutral/src/zof_neutral/resources/examples/polly",
        "-> ../../../../../../examples/polly",
    ]


def test_apply_moves_any_checkout_and_keeps_symlinks_working(repo: Path) -> None:
    result = _run(repo, "apply")
    assert result.returncode == 0, result.stderr
    assert (repo / "apps/desktop/x.mjs").is_file()
    assert (repo / "apps/web/src/hooks/a.ts").is_file()
    assert (repo / "scripts/dev/lint/__init__.py").is_file()
    assert not (repo / "web").exists()
    link = repo / "packages/neutral/src/zof_neutral/resources/examples/polly"
    assert os.readlink(link) == "../../../../../../examples/polly"
    assert (link / "agent.yaml").is_file()
    status = _git(repo, "status", "--porcelain")
    others = [line for line in status.splitlines() if not line.endswith("examples/polly")]
    assert all(line[0] == "R" for line in others), status


def test_apply_refuses_dirty_tree(repo: Path) -> None:
    (repo / "README.md").write_text("changed\n")
    result = _run(repo, "apply")
    assert result.returncode == 1
    assert "dirty" in result.stderr


def test_apply_refuses_untracked_files_and_moves_nothing(repo: Path) -> None:
    """An untracked file under a destination made `git mv` fail after earlier rules had moved."""
    rules = _RULES.replace(
        '[[rule]]\nfrom = "examples/**"',
        '[[rule]]\nfrom = "specs/**"\nto = "docs/specs/**"\n\n[[rule]]\nfrom = "examples/**"',
    )
    (repo / "specs").mkdir()
    (repo / "specs" / "a.md").write_text("spec\n")
    _git(repo, "add", "specs/a.md")
    _git(repo, "commit", "-q", "-m", "specs")
    (repo / "docs" / "specs").mkdir(parents=True)
    (repo / "docs" / "specs" / "notes.md").write_text("untracked\n")
    head = _git(repo, "rev-parse", "HEAD")

    result = _run(repo, "apply", rules=rules)

    assert result.returncode == 1
    assert "untracked" in result.stderr and "docs/specs/notes.md" in result.stderr
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
    assert (repo / "zof_neutral" / "cli_auth.py").is_file()


def test_apply_refuses_existing_destination_before_moving(repo: Path) -> None:
    (repo / "apps" / "web" / "src" / "hooks").mkdir(parents=True)
    (repo / "apps" / "web" / "src" / "hooks" / "a.ts").write_text("ignored copy\n")
    (repo / ".git" / "info" / "exclude").write_text("apps/\n")

    result = _run(repo, "apply")

    assert result.returncode == 1
    assert "apps/web/src/hooks/a.ts" in result.stderr
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
    assert (repo / "zof_neutral" / "cli_auth.py").is_file()


def test_map_path(repo: Path) -> None:
    result = _run(repo, "map-path", "web/electron/src/main.js", "zof_neutral/server/new_mod.py")
    assert result.stdout.split() == [
        "apps/desktop/src/main.js",
        "packages/neutral/src/zof_neutral/server/new_mod.py",
    ]


def test_drift_reports_files_added_since_base(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "newtop").mkdir()
    (repo / "newtop" / "a.py").write_text("")
    (repo / "web" / "src" / "b.ts").write_text('import "../electron/x.mjs";\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "dev moved on")
    result = _run(repo, "drift", "--since", base, "--tree", "HEAD")
    assert result.returncode == 1
    assert "unmapped: newtop/a.py" in result.stdout
    assert "added: web/src/b.ts -> apps/web/src/b.ts" in result.stdout


def _write_labels(repo: Path, *labels: str) -> Path:
    path = repo.parent / "labels.txt"
    path.write_text("".join(f"{label}\n" for label in labels))
    return path


def test_codemod_skips_stored_labels(repo: Path) -> None:
    src = repo / "zof_neutral" / "user.py"
    src.write_text(
        "from zof_neutral.cli_auth import x\n"
        'LABEL = "zof_neutral.cli_auth.intent"\n'
        'PATCH = "zof_neutral.cli_auth.x"\n'
        "import zof_neutral.cli_auth_extra\n"
    )
    labels = _write_labels(repo, "zof_neutral.cli_auth.intent")
    result = _run(
        repo, "codemod", "--from", "cli_auth", "--to", "cli.auth", "--labels", str(labels)
    )
    assert result.returncode == 0, result.stderr
    assert src.read_text() == (
        "from zof_neutral.cli.auth import x\n"
        'LABEL = "zof_neutral.cli_auth.intent"\n'
        'PATCH = "zof_neutral.cli.auth.x"\n'
        "import zof_neutral.cli_auth_extra\n"
    )


def test_codemod_skips_migrations(repo: Path) -> None:
    mig = repo / "zof_neutral" / "db" / "migrations" / "versions" / "0001.py"
    mig.parent.mkdir(parents=True)
    body = "from zof_neutral.cli_auth import x\n"
    mig.write_text(body)
    result = _run(
        repo,
        "codemod",
        "--from",
        "cli_auth",
        "--to",
        "cli.auth",
        "--labels",
        str(_write_labels(repo)),
    )
    assert result.returncode == 0, result.stderr
    assert mig.read_text() == body


def test_attr_only_codemod_keeps_entry_points(repo: Path) -> None:
    (repo / "zof_neutral" / "cli.py").write_text("def main():\n    pass\n\n_HostGroup = object\n")
    user = repo / "zof_neutral" / "user.py"
    user.write_text(
        "from zof_neutral.cli import main, _HostGroup\n"
        'mocker.patch("zof_neutral.cli._HostGroup")\n'
        'monkeypatch.setattr("zof_neutral.cli", "main", f)\n'
        'subprocess.run([sys.executable, "-m", "zof_neutral.cli", "--help"])\n'
        "import zof_neutral.cli\n"
        'x = "zof_neutral.cli.auth"\n'
    )
    (repo / "pyproject.toml").write_text(
        '[project.scripts]\nzof-neutral = "zof_neutral.cli:main"\n'
    )
    result = _run(
        repo,
        "codemod",
        "--attr-only",
        "--from",
        "cli",
        "--to",
        "cli.app",
        "--labels",
        str(_write_labels(repo)),
    )
    assert result.returncode == 0, result.stderr
    assert user.read_text() == (
        "from zof_neutral.cli.app import main, _HostGroup\n"
        'mocker.patch("zof_neutral.cli.app._HostGroup")\n'
        'monkeypatch.setattr("zof_neutral.cli.app", "main", f)\n'
        'subprocess.run([sys.executable, "-m", "zof_neutral.cli", "--help"])\n'
        "import zof_neutral.cli\n"
        'x = "zof_neutral.cli.auth"\n'
    )
    assert "zof_neutral.cli:main" in (repo / "pyproject.toml").read_text()


def test_root_codemod_code_only(repo: Path) -> None:
    (repo / "dev" / "lint" / "custom.py").write_text("")
    (repo / "dev" / "repro.py").write_text("")
    code = repo / "zof_neutral" / "runner.py"
    code.write_text(
        "from dev.lint import custom\n"
        "import dev.repro as repro\n"
        "# set up a dev. environment, see dev.repro\n"
        'CMD = [sys.executable, "-m", "dev.repro"]\n'
        'MOD = "dev.lint.custom"\n'
        'TEXT = "dev.notamodule"\n'
        '"""Docs: from dev.lint import custom."""\n'
    )
    prose = repo / "docs.md"
    prose.write_text("Set up a dev. environment with `python -m scripts.dev.repro`.\n")
    shell = repo / "run.sh"
    shell.write_text("python -m scripts.dev.repro --help\n")
    result = _run(repo, "codemod", "--from-root", "dev", "--to-root", "scripts.dev")
    assert result.returncode == 0, result.stderr
    assert code.read_text() == (
        "from scripts.dev.lint import custom\n"
        "import scripts.dev.repro as repro\n"
        "# set up a dev. environment, see dev.repro\n"
        'CMD = [sys.executable, "-m", "scripts.dev.repro"]\n'
        'MOD = "scripts.dev.lint.custom"\n'
        'TEXT = "dev.notamodule"\n'
        '"""Docs: from dev.lint import custom."""\n'
    )
    assert prose.read_text() == "Set up a dev. environment with `python -m scripts.dev.repro`.\n"
    assert shell.read_text() == "python -m scripts.dev.repro --help\n"


def test_relpaths_flags_cross_package_path(repo: Path) -> None:
    before = _run(repo, "relpaths", "--tree", "HEAD")
    assert before.returncode == 1
    assert "web/src/hooks/a.ts:1 ../../electron/x.mjs -> ../../../desktop/x.mjs" in before.stdout

    pre = _git(repo, "rev-parse", "HEAD").strip()
    assert _run(repo, "apply").returncode == 0
    _git(repo, "commit", "-q", "-am", "move")
    after = _run(repo, "relpaths", "--before", pre)
    assert after.returncode == 1
    assert "apps/web/src/hooks/a.ts" in after.stdout

    (repo / "apps/web/src/hooks/a.ts").write_text('import "../../../desktop/x.mjs";\n')
    fixed = _run(repo, "relpaths", "--before", pre)
    assert fixed.returncode == 0, fixed.stdout


def test_relpaths_covered_by_refs_passes(repo: Path) -> None:
    refs = textwrap.dedent(
        """
        [[edit]]
        file = "web/src/hooks/a.ts"
        old = "../../electron/x.mjs"
        new = "../../../desktop/x.mjs"
        """
    )
    result = _run(repo, "relpaths", "--tree", "HEAD", refs=refs)
    assert result.returncode == 0, result.stdout


def test_relpaths_join_form(repo: Path) -> None:
    (repo / "web/electron/scripts").mkdir(parents=True)
    (repo / "web/public").mkdir()
    (repo / "web/public/favicon.svg").write_text("")
    (repo / "web/electron/scripts/icons.js").write_text(
        'const p = path.join(__dirname, "..", "..", "public", "favicon.svg");\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "join")
    result = _run(repo, "relpaths", "--tree", "HEAD")
    assert (
        '"..", "..", "public", "favicon.svg" -> "..", "..", "web", "public", "favicon.svg"'
        in result.stdout
    )


def test_refs_each_edit_must_match(repo: Path) -> None:
    refs = textwrap.dedent(
        """
        [[edit]]
        file = "web/src/hooks/a.ts"
        old = "../../electron/x.mjs"
        new = "../../../desktop/x.mjs"

        [[edit]]
        file = "README.md"
        old = "no such text"
        new = "x"
        """
    )
    check = _run(repo, "refs", "--check", refs=refs)
    assert check.returncode == 1
    assert "README.md" in check.stdout and "no such text" in check.stdout

    good = refs.split('[[edit]]\nfile = "README.md"')[0]
    assert _run(repo, "refs", "--check", refs=good).returncode == 0
    assert _run(repo, "apply").returncode == 0
    applied = _run(repo, "refs", "--apply", refs=good)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "../../../desktop/x.mjs" in (repo / "apps/web/src/hooks/a.ts").read_text()


def test_refs_apply_twice_changes_nothing(repo: Path) -> None:
    refs = textwrap.dedent(
        """
        [[edit]]
        file = "README.md"
        old = "tests/visual"
        new = "packages/neutral/tests/visual"
        """
    )
    (repo / "README.md").write_text("tests/visual\n")
    assert _run(repo, "refs", "--apply", refs=refs).returncode == 0
    (repo / "README.md").write_text((repo / "README.md").read_text() + "branch: tests/visual\n")
    for _ in range(2):
        assert _run(repo, "refs", "--apply", refs=refs).returncode == 0
        assert (repo / "README.md").read_text() == (
            "packages/neutral/tests/visual\nbranch: packages/neutral/tests/visual\n"
        )


def test_refs_rewrite_maps_root_paths(repo: Path) -> None:
    (repo / "justfile").write_text(
        "web:\n    cd web/electron && pnpm --filter ./web build\n    pytest tests/ zof_neutral/x\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "justfile")
    refs = '[[rewrite]]\nfiles = ["justfile"]\n'
    assert _run(repo, "apply").returncode == 0
    result = _run(repo, "refs", "--apply", refs=refs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / "justfile").read_text() == (
        "web:\n    cd apps/desktop && pnpm --filter ./apps/web build\n"
        "    pytest packages/neutral/tests/ packages/neutral/src/zof_neutral/x\n"
    )


def test_refs_rewrite_skips_excluded_files(repo: Path) -> None:
    (repo / "tests" / "data.py").write_text('PATHS = ["web/src/a.ts"]\n')
    (repo / "tests" / "real.py").write_text('ROOT = "web/src/"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "data")
    refs = '[[rewrite]]\nfiles = ["tests/*.py"]\nexclude = ["tests/data.py"]\n'
    assert _run(repo, "apply").returncode == 0
    result = _run(repo, "refs", "--apply", refs=refs)
    assert result.returncode == 0, result.stdout + result.stderr
    tests = repo / "packages" / "neutral" / "tests"
    assert (tests / "data.py").read_text() == 'PATHS = ["web/src/a.ts"]\n'
    assert (tests / "real.py").read_text() == 'ROOT = "apps/web/src/"\n'


def test_check_links(repo: Path) -> None:
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text(
        "[ok](../README.md) [bad](../nope.md) [web](https://x.y) [frag](#top)\n"
    )
    result = _run(repo, "check-links")
    assert result.returncode == 1
    assert "docs/a.md" in result.stdout and "../nope.md" in result.stdout
    assert "../README.md" not in result.stdout


def test_prose_points_old_paths_at_their_new_place(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "NOTES.md").write_text(
        "See `web/src/hooks/a.ts`, web/src/hooks/ and https://x.dev/web/src; not web/gone.ts.\n"
    )
    _git(repo, "add", "NOTES.md")
    _git(repo, "commit", "-q", "-m", "notes")
    assert _run(repo, "apply").returncode == 0
    result = _run(repo, "prose", "--before", head)
    assert result.returncode == 0, result.stderr
    assert (repo / "NOTES.md").read_text() == (
        "See `apps/web/src/hooks/a.ts`, apps/web/src/hooks/ and https://x.dev/web/src;"
        " not web/gone.ts.\n"
    )


def test_labels_lists_non_module_strings(repo: Path) -> None:
    (repo / "zof_neutral" / "user.py").write_text(
        'A = "zof_neutral.cli_auth"\nB = "zof_neutral.recovery.intent"\n'
    )
    out = repo.parent / "labels-out.txt"
    result = _run(repo, "labels", "--out", str(out))
    assert result.returncode == 0, result.stderr
    assert out.read_text().splitlines() == ["zof_neutral.recovery.intent"]


def test_arith_lists_file_depth_users(repo: Path) -> None:
    (repo / "tests" / "test_b.py").write_text("ROOT = Path(__file__).resolve().parents[1]\n")
    (repo / "zof_neutral" / "x.py").write_text("HERE = Path(__file__).parent.parent\n")
    out = repo.parent / "arith-out.txt"
    result = _run(repo, "arith", "--out", str(out))
    assert result.returncode == 0, result.stderr
    assert out.read_text().splitlines() == ["tests/test_b.py", "zof_neutral/x.py"]


def test_committed_data_files_are_current() -> None:
    for command, name in (("labels", "stored_labels.txt"), ("arith", "file_arith.txt")):
        committed = (_SCRIPT.parent / name).read_text()
        result = subprocess.run(
            [sys.executable, str(_SCRIPT), "--repo", str(_REPO_ROOT), command, "--out", "-"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == committed, f"{name} is stale: rerun move_map.py {command}"


def test_rebase_script_refuses_dirty_tree(repo: Path) -> None:
    (repo / "README.md").write_text("dirty\n")
    result = subprocess.run(
        ["bash", str(_REBASE), "main"], cwd=repo, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "dirty" in result.stderr
