"""Docker sandboxes reach GitHub through a server-side credential proxy and never hold a token."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import threading
from collections.abc import Iterator
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.onboarding.sandboxes.test_docker import FakeEngine, _launcher, _start
from zof_neutral.inner.git_token_sources import (
    GitToken,
    GitTokenUnavailable,
    LateGitTokens,
    repository_upstream,
)
from zof_neutral.inner.local_credential_proxy import LocalCredentialProxy
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
    PROXIES,
    ProxyPlacement,
    git_proxy_config,
    github_repository,
    proxy_placement,
)
from zof_neutral.onboarding.sandboxes.docker import DockerSandboxError
from zof_neutral.onboarding.sandboxes.types import RepoWorkspace

REAL = "ghs_REAL_fake_repo_token_7b"
REPO = RepoWorkspace(url="https://github.com/acme/widgets.git", branch=None, repo_name="widgets")


class _Tokens:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def token(self, repository: str) -> GitToken:
        self.asked.append(repository)
        return GitToken(token=REAL, expires_at=1e12)


@pytest.fixture(autouse=True)
def _loopback_proxies(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        docker_sbx,
        "proxy_placement",
        lambda **_kwargs: ProxyPlacement("127.0.0.1", "server-container"),
    )
    yield
    for sandbox_id in PROXIES.sandbox_ids():
        PROXIES.stop(sandbox_id)


def _relay_port(engine: FakeEngine, sandbox_id: str) -> int:
    gateway_cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    relay = gateway_cmd.split("--extra-relay ", 1)[1].split(" ", 1)[0]
    port, _, target = relay.partition("=")
    assert target == f"server-container:{port}"
    return int(port)


def test_the_box_gets_a_proxy_route_and_session_token_but_never_the_repo_token() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    port = _relay_port(engine, sandbox_id)
    box = engine.containers[sandbox_id]["Spec"]
    script = box["Cmd"][-1]
    assert f"url.http://zof-neutral:{port}/repo-1.insteadOf" in script
    assert "https://github.com/acme/widgets.git" in script
    assert f"http.http://zof-neutral:{port}/.extraHeader" in script
    # Land may push to this route, the only plain-http remote the box's runner accepts.
    assert f"ZOF_NEUTRAL_GIT_PROXY_URL=http://zof-neutral:{port}" in box["Env"]
    # The launch-token credential helper is never wired for a proxied clone.
    assert "then wire_credentials" not in script
    everything = json.dumps([spec["Spec"] for spec in engine.containers.values()])
    assert REAL not in everything
    assert sandbox_id in PROXIES.sandbox_ids()


def test_the_relayed_port_answers_only_with_the_session_token() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    port = _relay_port(engine, sandbox_id)
    response = httpx.get(f"http://127.0.0.1:{port}/repo-1/info/refs", timeout=5)
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "session_token_invalid"}}


def test_without_a_token_source_the_box_gets_no_credentials_and_no_helper() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO])
    script = engine.containers[sandbox_id]["Spec"]["Cmd"][-1]
    assert "then wire_credentials" not in script
    assert "extraHeader" not in script
    env = engine.containers[sandbox_id]["Spec"]["Env"]
    assert not any(item.startswith("ZOF_NEUTRAL_GIT_PROXY_URL=") for item in env)
    assert PROXIES.sandbox_ids() == []


def test_a_proxy_that_cannot_start_refuses_the_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> LocalCredentialProxy:
        raise OSError("address in use")

    monkeypatch.setattr(PROXIES, "start", broken)
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    with pytest.raises(DockerSandboxError) as caught:
        _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    assert caught.value.reason == "credential_proxy_unavailable"
    assert sandbox_id not in engine.containers


def test_a_failed_launch_stops_its_proxy() -> None:
    engine = FakeEngine()
    engine.fail["create_container"] = docker_sbx.DockerApiError(500, "boom")
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    with pytest.raises(DockerSandboxError):
        _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    assert PROXIES.sandbox_ids() == []


def test_terminate_stops_the_proxy_and_closes_its_port() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    port = _relay_port(engine, sandbox_id)
    launcher.terminate(sandbox_id)
    assert PROXIES.sandbox_ids() == []
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()


def test_maintenance_stops_the_proxy_of_a_box_removed_elsewhere() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    del engine.containers[sandbox_id]
    # The server builds a fresh launcher for each maintenance run.
    _launcher(engine).run_maintenance()
    assert PROXIES.sandbox_ids() == []


def test_the_box_is_labelled_with_where_its_proxy_listens() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    port = _relay_port(engine, sandbox_id)
    labels = engine.containers[sandbox_id]["Labels"]
    assert labels["neutral.zof.ai/credential-proxy"] == f"127.0.0.1:{port}"


def test_after_a_server_restart_a_box_without_its_proxy_is_stopped_with_its_files() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    # A restart loses every in-process proxy; the box is still running.
    PROXIES.stop(sandbox_id)
    _launcher(engine).run_maintenance()
    assert engine.containers[sandbox_id]["State"] == "exited"
    assert f"{sandbox_id}-gw" not in engine.containers
    assert f"{sandbox_id}-home" in engine.volumes


def test_a_box_is_stopped_even_when_something_else_took_its_proxy_port() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    port = _relay_port(engine, sandbox_id)
    PROXIES.stop(sandbox_id)
    other_replica = socket.socket()
    other_replica.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    other_replica.bind(("127.0.0.1", port))
    other_replica.listen(1)
    try:
        _launcher(engine).run_maintenance()
    finally:
        other_replica.close()
    # A listener on the port is not proof of the box's own proxy; never trust it.
    assert engine.containers[sandbox_id]["State"] == "exited"


def test_a_stopped_box_loses_its_credentials_and_a_restart_gets_new_ones() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    old_port = _relay_port(engine, sandbox_id)
    revoked: list[str] = []
    PROXIES._cleanups[sandbox_id].append(lambda: revoked.append(sandbox_id))
    launcher.stop(sandbox_id)
    assert PROXIES.sandbox_ids() == [] and revoked == [sandbox_id]
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", old_port), timeout=2).close()

    launcher.resume(sandbox_id)
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    port = _relay_port(engine, sandbox_id)
    script = engine.containers[sandbox_id]["Spec"]["Cmd"][-1]
    assert f"url.http://zof-neutral:{port}/repo-1.insteadOf" in script
    assert "--unset-all" in script and "git clone" not in script
    assert PROXIES.sandbox_ids() == [sandbox_id]


def test_maintenance_leaves_the_proxy_of_a_box_that_is_starting_again() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    engine.containers[sandbox_id]["State"] = "exited"
    with docker_sbx._changing_box(sandbox_id):
        _launcher(engine).run_maintenance()
    assert PROXIES.sandbox_ids() == [sandbox_id]


def test_a_restart_drops_the_git_settings_of_the_earlier_proxy(tmp_path: Path) -> None:
    env = {**os.environ, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    env.pop("GIT_CONFIG_GLOBAL", None)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "config", "--global", *args], env=env, capture_output=True, text=True
        ).stdout

    for key, value in git_proxy_config("http://zof-neutral:41", "old", [("repo-1", "acme/w")]):
        git("--add", key, value)
    git("--add", "url.http://other:41/x.insteadOf", "https://example.com/")
    git("user.name", "Someone")
    (tmp_path / ".gitconfig.lock").touch()
    reset = "set -e\n" + docker_sbx._reset_git_proxy_command("zof-neutral") + "echo done"
    # Twice: a box with nothing to drop must start too.
    for _ in range(2):
        ran = subprocess.run(["bash", "-c", reset], env=env, capture_output=True, text=True)
        assert ran.stdout.strip() == "done", ran.stderr
    settings = git("--list")
    assert "zof-neutral" not in settings and "old" not in settings
    assert "url.http://other:41/x.insteadof" in settings and "user.name=Someone" in settings


def test_a_running_box_with_a_live_proxy_here_is_left_running() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, repos=[REPO], git_tokens=_Tokens())
    _launcher(engine).run_maintenance()
    assert engine.containers[sandbox_id]["State"] == "running"
    assert sandbox_id in PROXIES.sandbox_ids()


def test_repos_off_github_need_no_proxy() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    repo = RepoWorkspace(url="https://example.com/org/app.git", branch=None, repo_name="app")
    _start(launcher, sandbox_id, repos=[repo], git_tokens=_Tokens())
    assert " --extra-relay " not in engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    # Not even the launch-token helper: the box holds no way to fetch a token.
    assert "then wire_credentials" not in engine.containers[sandbox_id]["Spec"]["Cmd"][-1]
    assert PROXIES.sandbox_ids() == []


def test_gh_in_a_docker_box_fails_with_a_clear_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(docker_sbx, "_SHIM_DIR", str(tmp_path / "bin"))
    script = docker_sbx._gh_shim_command() + "gh pr create --fill\n"
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stderr.strip() == docker_sbx.GH_OFF_MESSAGE


def test_every_docker_box_puts_the_gh_notice_first_on_path() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    script = engine.containers[sandbox_id]["Spec"]["Cmd"][-1]
    assert "export PATH=/sandbox/.zof-neutral/bin:$PATH" in script
    assert script.index("export PATH=/sandbox/.zof-neutral/bin") < script.index("zof-neutral host")


def test_capabilities_declare_the_credential_proxy() -> None:
    assert _launcher(FakeEngine()).capabilities.uses_credential_proxy is True


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme/widgets.git", "acme/widgets"),
        ("https://github.com/acme/widgets", "acme/widgets"),
        ("https://github.com/acme/my.repo.git", "acme/my.repo"),
        ("git@github.com:acme/widgets.git", None),
        ("https://example.com/acme/widgets.git", None),
        ("https://github.com/acme/widgets/tree/main", None),
        ("https://user@github.com/acme/widgets.git", None),
        ("https://github.com/acme/...git", None),
    ],
)
def test_only_github_https_urls_get_a_proxy_route(url: str, expected: str | None) -> None:
    assert github_repository(url) == expected


def test_placement_listens_only_where_the_gateway_relays() -> None:
    assert proxy_placement(
        server_container="srv", docker_desktop=False, bridge_gateways=[]
    ) == ProxyPlacement("0.0.0.0", "srv")
    assert proxy_placement(
        server_container=None, docker_desktop=True, bridge_gateways=["172.18.0.1"]
    ) == ProxyPlacement("127.0.0.1", "host.docker.internal")
    assert proxy_placement(
        server_container=None, docker_desktop=False, bridge_gateways=["fd00::1", "172.18.0.1"]
    ) == ProxyPlacement("172.18.0.1", "172.18.0.1")
    with pytest.raises(ValueError):
        proxy_placement(server_container=None, docker_desktop=False, bridge_gateways=[])


# ── a real git clone through the proxy, with a fake GitHub ─────────────────


class _FakeGitHub(SimpleHTTPRequestHandler):
    """Dumb-HTTP git that serves only to the repo token, as GitHub would."""

    def do_GET(self) -> None:
        expected = "Basic " + base64.b64encode(f"x-access-token:{REAL}".encode()).decode()
        if self.headers.get("Authorization") != expected:
            self.send_response(401)
            self.end_headers()
            return
        self.path = self.path.split("?", 1)[0]
        super().do_GET()

    def log_message(self, *_args: object) -> None:
        pass


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_clone_works_through_the_proxy_and_leaves_no_token_behind(tmp_path: Path) -> None:
    def git(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
        ).stdout

    base_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    (tmp_path / "home").mkdir()
    source = tmp_path / "source"
    source.mkdir()
    git("init", "-q", "-b", "main", cwd=source, env=base_env)
    (source / "README.md").write_text("hello from the fake upstream\n")
    git("add", "README.md", cwd=source, env=base_env)
    git(
        "-c", "user.name=t", "-c", "user.email=t@example.com",
        "commit", "-q", "-m", "init", cwd=source, env=base_env,
    )  # fmt: skip
    served = tmp_path / "served" / "acme"
    served.mkdir(parents=True)
    git("clone", "-q", "--bare", str(source), str(served / "widgets.git"), env=base_env)
    git("update-server-info", cwd=served / "widgets.git", env=base_env)

    upstream = HTTPServer(
        ("127.0.0.1", 0), partial(_FakeGitHub, directory=str(tmp_path / "served"))
    )
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    proxy = LocalCredentialProxy(
        [
            repository_upstream(
                "repo-1",
                "acme/widgets",
                _Tokens(),
                origin=f"http://127.0.0.1:{upstream.server_address[1]}",
            )
        ]
    )
    proxy.start()
    try:
        box_env = base_env | {"GIT_CONFIG_GLOBAL": str(tmp_path / "home" / ".gitconfig")}
        for key, value in git_proxy_config(
            proxy.base_url, proxy.session_token, [("repo-1", "acme/widgets")]
        ):
            git("config", "--global", "--add", key, value, env=box_env)
        clone = tmp_path / "box" / "widgets"
        argv = ["clone", "-q", "https://github.com/acme/widgets.git", str(clone)]
        git(*argv, env=box_env)
        assert (clone / "README.md").read_text() == "hello from the fake upstream\n"
        # Without the session token the same route is refused.
        refused = httpx.get(f"{proxy.base_url}/repo-1/info/refs", timeout=5)
        assert refused.status_code == 401
    finally:
        proxy.stop()
        upstream.shutdown()
    box_files = [tmp_path / "home", tmp_path / "box"]
    for root in box_files:
        for path in root.rglob("*"):
            if path.is_file():
                assert REAL.encode() not in path.read_bytes(), path
    assert REAL not in json.dumps([box_env, argv])


class _PublicOnlyGitHub(SimpleHTTPRequestHandler):
    """Dumb-HTTP git as GitHub answers a stranger: public repos, and 401 for all others."""

    credentials: list[str]

    def do_GET(self) -> None:
        for name in ("Authorization", "Cookie", "Proxy-Authorization"):
            if self.headers.get(name):
                self.credentials.append(name)
        self.path = self.path.split("?", 1)[0]
        if not self.path.startswith("/acme/widgets.git/"):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="GitHub"')
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, *_args: object) -> None:
        pass


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_repo_that_isnt_connected_clones_only_when_public_and_uses_no_saved_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    base_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
    }

    def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=base_env, capture_output=True, text=True, timeout=60
        )

    source = tmp_path / "source"
    source.mkdir()
    assert git("init", "-q", "-b", "main", cwd=source).returncode == 0
    (source / "README.md").write_text("public\n")
    assert git("add", "README.md", cwd=source).returncode == 0
    made = git(
        "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i",
        cwd=source,
    )  # fmt: skip
    assert made.returncode == 0, made.stderr
    bare = tmp_path / "served" / "acme" / "widgets.git"
    bare.parent.mkdir(parents=True)
    assert git("clone", "-q", "--bare", str(source), str(bare)).returncode == 0
    assert git("update-server-info", cwd=bare).returncode == 0

    seen: list[str] = []
    handler = type("_Handler", (_PublicOnlyGitHub,), {"credentials": seen})
    upstream = HTTPServer(("127.0.0.1", 0), partial(handler, directory=str(tmp_path / "served")))
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{upstream.server_address[1]}"

    async def not_connected() -> Any:
        raise GitTokenUnavailable("zof_not_connected")

    # Logins lying around on the server and in the box, which must never be picked up.
    saved = "machine 127.0.0.1 login someone password ambient-secret\n"
    server_home = tmp_path / "server-home"
    server_home.mkdir()
    for folder in (server_home, home):
        (folder / ".netrc").write_text(saved)
        (folder / ".netrc").chmod(0o600)
    monkeypatch.setenv("HOME", str(server_home))
    monkeypatch.setenv("NETRC", str(server_home / ".netrc"))
    asked = tmp_path / "helper-asked"
    helper = f"!f() {{ touch {asked}; echo username=someone; echo password=ambient-secret; }}; f"

    proxy = LocalCredentialProxy(
        [
            repository_upstream(name, repo, LateGitTokens(not_connected), origin=origin)
            for name, repo in (("repo-1", "acme/widgets"), ("repo-2", "acme/hidden"))
        ]
    )
    proxy.start()
    try:
        settings = git_proxy_config(
            proxy.base_url,
            proxy.session_token,
            [("repo-1", "acme/widgets"), ("repo-2", "acme/hidden")],
        )
        for key, value in [*settings, ("credential.helper", helper)]:
            assert git("config", "--global", "--add", key, value).returncode == 0
        public = git("clone", "-q", "https://github.com/acme/widgets.git", str(tmp_path / "a"))
        hidden = git("clone", "-q", "https://github.com/acme/hidden.git", str(tmp_path / "b"))
    finally:
        proxy.stop()
        upstream.shutdown()
    assert public.returncode == 0, public.stderr
    assert (tmp_path / "a" / "README.md").read_text() == "public\n"
    assert hidden.returncode != 0
    # Git shows the reason, so the failed launch does too.
    assert "press Connect to Zof on the Tests page" in hidden.stderr
    assert seen == []
    assert not asked.exists()
