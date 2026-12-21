"""``zof-neutral room ROOM --take``: the room's work lands on a new branch, nothing else moves."""

from __future__ import annotations

import asyncio
import base64
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from zof_neutral import room_bring_cli, room_cli
from zof_neutral.runner.neutral_room_take import take_work

ROOM = {"id": "conv_room", "title": "Checkout retry", "labels": {"neutral.agent.codex": "{}"}}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(folder: Path, message: str) -> str:
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", message)
    return _git(folder, "rev-parse", "HEAD")


class _Result:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self.body = status, body


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    """The room's folder with an agent's work, and the person's own clone with a local edit."""
    room = tmp_path / "room"
    room.mkdir()
    _git(room, "init", "-q", "-b", "main")
    _git(room, "config", "user.email", "dev@example.com")
    _git(room, "config", "user.name", "Dev")
    (room / "app.py").write_text("v1\n")
    _commit(room, "base")
    home = tmp_path / "home"
    _git(tmp_path, "clone", "-q", str(room), str(home))
    (room / "app.py").write_text("v2\n")
    (room / "new.py").write_text("x\n")
    (room / ".env").write_text("TOKEN=not-real\n")
    _commit(room, "agent turn")
    # The person's own unsaved edit, which taking must leave alone.
    (home / "notes.txt").write_text("mine\n")
    return room.resolve(), home.resolve()


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, repos: tuple[Path, Path]) -> list[Any]:
    from zof_neutral import cli

    room, home = repos
    sent: list[Any] = []

    def answer(
        base_url: str, method: str, path: str, params: Any = None, json_body: Any = None, **_: Any
    ) -> _Result:
        sent.append((method, path, json_body))
        if path == "/v1/me":
            return _Result(200, {"user_id": "u_me"})
        if path == "/v1/sessions":
            return _Result(200, {"data": [{**ROOM, "owner": "u_me"}]})
        if path == "/v1/sessions/conv_room":
            return _Result(200, ROOM)
        if path == "/v1/sessions/conv_room/take":
            # The real runner step builds the answer from the room's real repository.
            taken = asyncio.run(take_work(room, json_body["have"], folder=str(room)))
            named = {"what": "agent", "name": "Codex", "agent": "codex"}
            return _Result(200, {**taken, **(named if json_body.get("agent") else {})})
        return _Result(404, {})

    monkeypatch.setattr(cli, "_resolve_attach_server", lambda s, c: "http://s")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_host_http_json", answer)
    monkeypatch.setattr(room_bring_cli, "_at_terminal", lambda: True)
    monkeypatch.chdir(home)
    return sent


def test_take_makes_a_new_branch_and_leaves_the_checkout_as_it_was(server, repos):
    _, home = repos
    head = _git(home, "rev-parse", "HEAD")

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"], input="y\n")

    assert result.exit_code == 0, result.output
    assert "The landed work from Checkout retry: 2 files" in result.output
    assert "added     new.py" in result.output and "modified  app.py" in result.output
    assert "Left out (looks like secrets): .env" in result.output
    assert "git switch neutral/checkout-retry" in result.output
    assert _git(home, "show", "neutral/checkout-retry:app.py") == "v2"
    assert ".env" not in _git(home, "ls-tree", "--name-only", "neutral/checkout-retry")
    # Same branch, same commit, the person's unsaved file untouched.
    assert _git(home, "branch", "--show-current") == "main"
    assert _git(home, "rev-parse", "HEAD") == head
    assert _git(home, "status", "--porcelain") == "?? notes.txt"
    take = [body for method, path, body in server if path.endswith("/take")]
    assert take == [{"have": [head]}]


def test_an_agents_work_gets_its_own_branch_and_a_taken_name_is_not_reused(server, repos):
    _, home = repos
    _git(home, "branch", "neutral/checkout-retry-codex")

    result = CliRunner().invoke(
        room_cli.room, ["Checkout retry", "--take", "--agent", "Codex"], input="y\n"
    )

    assert result.exit_code == 0, result.output
    assert "Codex's work from Checkout retry" in result.output
    assert _git(home, "show", "neutral/checkout-retry-codex-2:new.py") == "x"
    take = [body for method, path, body in server if path.endswith("/take")]
    assert take[0]["agent"] == "Codex"


def test_taking_the_same_work_again_makes_no_second_branch(server, repos):
    _, home = repos
    CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"], input="y\n")

    again = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"], input="y\n")

    assert again.exit_code == 0, again.output
    assert "already on neutral/checkout-retry" in again.output
    assert _git(home, "branch", "--list", "neutral/*").split() == ["neutral/checkout-retry"]


def test_no_makes_no_branch(server, repos):
    _, home = repos
    before = _git(home, "count-objects")

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"], input="n\n")

    assert result.exit_code == 1
    assert "Nothing was changed." in result.output
    assert _git(home, "branch", "--list", "neutral/*") == ""
    # No yet means nothing was written: not even the work's objects.
    assert _git(home, "count-objects") == before


def test_without_a_terminal_nothing_is_made(server, repos, monkeypatch):
    _, home = repos
    monkeypatch.setattr(room_bring_cli, "_at_terminal", lambda: False)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"])

    assert result.exit_code == room_bring_cli.NEEDS_PERSON
    assert _git(home, "branch", "--list", "neutral/*") == ""


def test_outside_a_git_checkout_it_says_where_to_run_it(server, monkeypatch, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"])

    assert result.exit_code == room_bring_cli.REFUSED
    assert "inside a Git checkout of the room's repository" in result.output


def test_work_this_checkout_already_has_is_not_taken_again(server, repos):
    _, home = repos
    _git(home, "pull", "-q")

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"])

    assert result.exit_code == 0, result.output
    assert "already in this checkout" in result.output


def _serve(monkeypatch, room: Path, base: str, *parents: str, ref: str = "refs/heads/made") -> str:
    """Answer --take with a hand-made commit of the room's index on *parents*, named *ref*."""
    from zof_neutral import cli

    tree = _git(room, "write-tree")
    made = _git(room, "commit-tree", tree, *[f for p in parents for f in ("-p", p)], "-m", "x")
    _git(room, "update-ref", "refs/heads/made", made)
    bundle = room / "made.bundle"
    _git(room, "bundle", "create", "-q", str(bundle), "refs/heads/made", f"^{base}")
    sent = {"commit": made, "base": base, "files": [], "withheld": []}
    head, _, pack = bundle.read_bytes().partition(b"\n\n")
    # The name is the room computer's to choose; a crafted one must never reach git as an option.
    head = head.replace(b" refs/heads/made", b" " + ref.encode())
    sent["bundle"] = base64.b64encode(head + b"\n\n" + pack).decode()
    answers = cli._host_http_json

    def answer(**kwargs: Any) -> Any:
        if kwargs["path"].endswith("/take"):
            return _Result(200, sent)
        return answers(**kwargs)

    monkeypatch.setattr(cli, "_host_http_json", answer)
    return made


def _absent(home: Path, commit: str) -> bool:
    found = subprocess.run(["git", "cat-file", "-e", commit], cwd=home, check=False)
    return found.returncode != 0


def test_a_copy_holding_a_secret_looking_file_is_refused(server, repos, monkeypatch):
    room, home = repos
    base = _git(home, "rev-parse", "HEAD")
    _git(room, "add", "-f", ".env")
    made = _serve(monkeypatch, room, base, base)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"], input="y\n")

    assert result.exit_code == 1
    assert "look like secrets: .env" in result.output
    assert _git(home, "branch", "--list", "neutral/*") == ""
    # It was read beside the repository, never written into it.
    assert _absent(home, made)


@pytest.mark.parametrize(
    "ref",
    [
        "--upload-pack=touch-owned",
        "+refs/heads/made:refs/heads/main",
        "refs/heads/made:refs/heads/main",
        "refs/heads/../made",
        "-refs/heads/made",
        "made",
    ],
)
def test_a_crafted_ref_name_in_the_bundle_is_refused(server, repos, monkeypatch, ref):
    room, home = repos
    base = _git(home, "rev-parse", "HEAD")
    made = _serve(monkeypatch, room, base, base, ref=ref)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"], input="y\n")

    assert result.exit_code == 1, result.output
    assert "didn't arrive as expected" in result.output
    assert _git(home, "rev-parse", "main") == base
    assert _git(home, "branch", "--list", "neutral/*") == ""
    assert _absent(home, made)
    assert not (home / "touch-owned").exists()


def test_a_merge_bringing_extra_history_is_refused(server, repos, monkeypatch):
    room, home = repos
    base = _git(home, "rev-parse", "HEAD")
    extra = _git(room, "rev-parse", "HEAD")
    made = _serve(monkeypatch, room, base, base, extra)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--take"], input="y\n")

    assert result.exit_code == 1
    assert "didn't arrive as expected" in result.output
    assert _absent(home, made) and _absent(home, extra)


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["Checkout retry", "--agent", "Codex"], "--agent goes with --take"),
        (["Checkout retry", "--take", "--bring"], "not both"),
        (["--take"], "Name the room"),
    ],
)
def test_take_options_that_dont_fit_are_refused(args, said):
    result = CliRunner().invoke(room_cli.room, args)

    assert result.exit_code == 2
    assert said in result.output
