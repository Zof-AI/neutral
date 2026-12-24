"""The Docker guide's recovery, backup and rollback commands, run on the real server image."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests._helpers.repo_paths import REPO_ROOT

pexpect = pytest.importorskip("pexpect")

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("DOCKER_BOX_E2E_IMAGE"), reason="runs in the real-Docker lane"
    ),
    pytest.mark.timeout(3600),
]

_GUIDE = REPO_ROOT / "deploy/docker/README.md"


def _commands(after: str, *, block: int = 0) -> str:
    """A shell block in the Docker guide, counted from 0 below the text *after*."""
    _, found, rest = _GUIDE.read_text().partition(after)
    assert found, after
    return re.findall(r"```bash\n(.*?)```", rest, re.DOTALL)[block]


class _Stack:
    def __init__(self, folder: Path, port: int) -> None:
        self.folder = folder
        self.url = f"http://127.0.0.1:{port}"

    def attempt(self, script: str) -> subprocess.CompletedProcess[str]:
        # As pasted into a shell: only what the script itself says stops it.
        return subprocess.run(
            ["bash", "-c", script],
            cwd=self.folder,
            capture_output=True,
            text=True,
            timeout=900,
        )

    def run(self, script: str) -> str:
        ran = self.attempt(script)
        assert ran.returncode == 0, f"{script}\n{ran.stdout}\n{ran.stderr}"
        return ran.stdout

    def sign_in(self, password: str) -> httpx.Response:
        body = {"username": "admin", "password": password}
        return httpx.post(f"{self.url}/auth/login", json=body, timeout=30)

    def wait_until_ready(self) -> None:
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.url}/health", timeout=5).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(2)
        pytest.fail(self.run("docker compose logs --tail 80 zof-neutral"))


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Stack]:
    # Compose prefers the environment to .env, and the suite sets its own sign-in mode there.
    for name in [name for name in os.environ if name.startswith("ZOF_NEUTRAL_")]:
        monkeypatch.delenv(name)
    build = "docker build -q -t neutral-server-e2e:test -f deploy/docker/Dockerfile ."
    subprocess.run(build.split(), cwd=REPO_ROOT, check=True)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    shutil.copy(REPO_ROOT / "deploy/docker/docker-compose.yaml", tmp_path)
    (tmp_path / ".env").write_text(
        f"COMPOSE_PROJECT_NAME=recovery-{uuid.uuid4().hex[:8]}\n"
        "POSTGRES_PASSWORD=example\n"
        "ZOF_NEUTRAL_IMAGE=neutral-server-e2e\n"
        "ZOF_NEUTRAL_IMAGE_TAG=test\n"
        f"ZOF_NEUTRAL_PORT={port}\n"
        "ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_PASSWORD=first-password-1\n"
    )
    (tmp_path / "zof.env").write_text(
        "ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_USERNAME=admin\nZOF_NEUTRAL_CREDENTIAL_CIPHER=local\n"
    )
    running = _Stack(tmp_path, port)
    try:
        running.run("docker compose up -d")
        running.wait_until_ready()
        yield running
    finally:
        subprocess.run(["docker", "compose", "down", "-v"], cwd=tmp_path, check=False)


def test_guide_commands_recover_an_account_and_restore_a_backup(stack: _Stack) -> None:
    before = stack.sign_in("first-password-1")
    assert before.status_code == 200, before.text
    earlier = {"Authorization": f"Bearer {before.json()['token']}"}
    assert httpx.get(f"{stack.url}/auth/me", headers=earlier).status_code == 200

    # On a terminal: asks twice and shows nothing.
    typed = _commands("### Locked out").strip().replace("<username>", "admin")
    terminal = pexpect.spawn("bash", ["-c", typed], cwd=str(stack.folder), encoding="utf-8")
    shown = ""
    for prompt in ("New password for admin", "Repeat"):
        terminal.expect(prompt, timeout=120)
        shown += terminal.before
        time.sleep(1)
        terminal.sendline("second-password-2")
    terminal.expect(pexpect.EOF, timeout=120)
    shown += terminal.before
    assert "Password changed for admin" in shown
    assert "second-password-2" not in shown
    assert httpx.get(f"{stack.url}/auth/me", headers=earlier).status_code == 401
    assert stack.sign_in("first-password-1").status_code == 401
    assert stack.sign_in("second-password-2").status_code == 200

    data_files = (
        "docker compose exec -T zof-neutral sh -c "
        "'cd /data && find . -type f ! -name \"*.log\" | sort'"
    )
    key = "docker compose exec -T zof-neutral sha256sum /data/credential-key"
    files_then, key_then = stack.run(data_files), stack.run(key)
    assert "accounts-cookie-secret" in files_then

    back_up = _commands("**Back up.**")
    # A dump that fails is reported, and the server still comes back.
    broken = stack.attempt(back_up.replace("pg_dump -Fc", "pg_dump -Fc --no-such-option"))
    assert broken.returncode != 0
    assert "Backup is complete" not in broken.stdout
    stack.wait_until_ready()
    time.sleep(1)
    said = stack.run(back_up)
    backup = said.rpartition("Backup is complete: ")[2].split()[0]
    assert (stack.folder / backup / "env").is_file()
    stack.wait_until_ready()

    # From a script, after the backup, so the rollback must undo it.
    (stack.folder / "password.txt").write_text("third-password-3\n")
    scripted = _commands("### Locked out", block=1).replace("<username>", "admin")
    assert "third-password-3" not in stack.run(scripted)
    assert not (stack.folder / "password.txt").exists()
    assert stack.sign_in("third-password-3").status_code == 200
    stack.run(
        "docker compose exec -T zof-neutral sh -c "
        "'echo changed > /data/credential-key; echo new > /data/added-later'"
    )
    key_now = stack.run(key)

    roll_back = _commands("**Roll back.**")
    assert "backup/YYYY-MM-DD-HHMMSS" in roll_back
    for name in ("database.dump", "data.tar.gz"):
        whole = (stack.folder / backup / name).read_bytes()
        for damage, content in (
            ("missing", None),
            ("empty", b""),
            ("cut", whole[: len(whole) * 9 // 10]),
        ):
            bad = stack.folder / "backup" / f"{damage}-{name}"
            shutil.copytree(stack.folder / backup, bad)
            (bad / name).unlink()
            if content is not None:
                (bad / name).write_bytes(content)
            refused = stack.attempt(
                roll_back.replace("backup/YYYY-MM-DD-HHMMSS", f"backup/{bad.name}")
            )
            assert refused.returncode != 0, (damage, name, refused.stdout, refused.stderr)
            assert "Backup is restored" not in refused.stdout
            stack.run("docker compose up -d")
            stack.wait_until_ready()
            assert stack.sign_in("third-password-3").status_code == 200, (damage, name)
            assert stack.run(key) == key_now
            assert "added-later" in stack.run(data_files)

    # A database a newer version has moved on.
    stack.run(
        "echo \"UPDATE alembic_version SET version_num = 'from-the-future'\" | "
        "docker compose exec -T postgres sh -c "
        '\'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"\''
    )
    roll_back = roll_back.replace("backup/YYYY-MM-DD-HHMMSS", backup)
    assert "Backup is restored" in stack.run(roll_back)
    stack.run("docker compose up -d")
    stack.wait_until_ready()

    assert stack.sign_in("second-password-2").status_code == 200
    assert stack.run(key) == key_then
    assert "./.before-rollback/added-later" in stack.run(data_files)

    # A second rollback won't replace the kept copy; deleting it is the last step.
    again = stack.attempt(roll_back)
    assert again.returncode != 0
    assert "Delete the copy kept" in again.stderr
    assert stack.sign_in("second-password-2").status_code == 200
    stack.run("set -e\n" + _commands("**Roll back.**", block=1))
    assert "before-rollback" not in stack.run(data_files)
    databases = "docker compose exec -T postgres sh -c 'psql -U \"$POSTGRES_USER\" -lqt'"
    assert "before_rollback" not in stack.run(databases)
