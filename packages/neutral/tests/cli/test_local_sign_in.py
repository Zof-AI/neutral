"""``zof-neutral start`` opens this machine's own server already signed in, and nothing else."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from zof_neutral import cli
from zof_neutral.cli_diagnostics import suppresses_recovery_hint

_LOCAL = "http://127.0.0.1:6767"
_LINK = f"{_LOCAL}/auth/magic/redeem?t=one-use"


class _Calls:
    def __init__(self, response: httpx.Response | Exception) -> None:
        self.response = response
        self.posts: list[tuple[str, dict[str, str]]] = []

    def post(self, url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        self.posts.append((url, headers))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _answer(status: int, body: Any) -> httpx.Response:  # type: ignore[explicit-any]
    return httpx.Response(status, json=body, request=httpx.Request("POST", _LOCAL))


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    tokens: dict[str, str | None] = {_LOCAL: "cli-token"}
    monkeypatch.setattr(
        "zof_neutral.cli_auth.load_token",
        lambda url, min_remaining_seconds=0.0: tokens.get(url.rstrip("/")),
    )
    return tokens


def _server(monkeypatch: pytest.MonkeyPatch, response: httpx.Response | Exception) -> _Calls:
    calls = _Calls(response)
    monkeypatch.setattr(httpx, "post", calls.post)
    return calls


def test_a_local_server_gives_a_one_use_sign_in_link(
    monkeypatch: pytest.MonkeyPatch, signed_in: dict[str, str | None]
) -> None:
    calls = _server(monkeypatch, _answer(200, {"redeem_url": _LINK}))
    assert cli._local_sign_in_url(_LOCAL) == _LINK
    assert calls.posts == [(f"{_LOCAL}/auth/magic", {"Authorization": "Bearer cli-token"})]


@pytest.mark.parametrize(
    "server",
    ["https://neutral.example.com", "http://10.0.0.5:6767", "https://127.0.0.1:6767"],
)
def test_a_server_elsewhere_is_never_asked(
    monkeypatch: pytest.MonkeyPatch, signed_in: dict[str, str | None], server: str
) -> None:
    signed_in[server] = "cli-token"
    calls = _server(monkeypatch, _answer(200, {"redeem_url": _LINK}))
    assert cli._local_sign_in_url(server) is None
    assert calls.posts == []


def test_without_a_saved_sign_in_the_first_admin_is_still_made_in_the_browser(
    monkeypatch: pytest.MonkeyPatch, signed_in: dict[str, str | None]
) -> None:
    signed_in.clear()
    calls = _server(monkeypatch, _answer(200, {"redeem_url": _LINK}))
    assert cli._local_sign_in_url(_LOCAL) is None
    assert calls.posts == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.ConnectError("refused"),
        _answer(404, {"detail": "Not Found"}),
        _answer(401, {"error": "not authenticated"}),
        _answer(200, {"redeem_url": "https://elsewhere.example.com/auth/magic/redeem?t=x"}),
        _answer(200, {"redeem_url": "http://127.0.0.1:9999/auth/magic/redeem?t=x"}),
        _answer(200, {}),
        httpx.Response(200, text="<html>", request=httpx.Request("POST", _LOCAL)),
    ],
)
def test_any_other_answer_opens_the_plain_address(
    monkeypatch: pytest.MonkeyPatch,
    signed_in: dict[str, str | None],
    response: httpx.Response | Exception,
) -> None:
    _server(monkeypatch, response)
    assert cli._local_sign_in_url(_LOCAL) is None


def test_the_browser_gets_the_link_but_the_terminal_only_the_address(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    signed_in: dict[str, str | None],
) -> None:
    _server(monkeypatch, _answer(200, {"redeem_url": _LINK}))
    opened: list[str] = []

    def refuse(url: str, *, desktop: bool = False) -> bool:
        opened.append(url)
        return False

    monkeypatch.setattr("zof_neutral.conversation_browser.open_conversation_url", refuse)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    cli._maybe_open_host_web_ui(
        _LOCAL, non_interactive=False, no_open=False, open_in_desktop=False, cfg={}
    )
    assert opened == [_LINK]
    out = capsys.readouterr()
    assert "one-use" not in out.out + out.err
    assert f"Open the Neutral web UI: {_LOCAL}" in out.err


def test_nothing_is_minted_when_nothing_opens(
    monkeypatch: pytest.MonkeyPatch, signed_in: dict[str, str | None]
) -> None:
    calls = _server(monkeypatch, _answer(200, {"redeem_url": _LINK}))
    cli._maybe_open_host_web_ui(
        _LOCAL, non_interactive=False, no_open=True, open_in_desktop=False, cfg={}
    )
    assert calls.posts == []


class _Info:
    """``/v1/info`` answering ``needs_setup`` from a script, one answer per call."""

    def __init__(self, answers: list[bool | Exception]) -> None:
        self.answers = answers
        self.calls = 0

    def get(self, url: str, *, timeout: float) -> httpx.Response:
        assert url == f"{_LOCAL}/v1/info"
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json={"needs_setup": answer}, request=httpx.Request("GET", url))


def _first_run(
    monkeypatch: pytest.MonkeyPatch, answers: list[bool | Exception], *, tty: bool = True
) -> tuple[_Info, list[str]]:
    info = _Info(answers)
    opened: list[str] = []
    monkeypatch.setattr(httpx, "get", info.get)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: tty)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    def opener(url: str, *, desktop: bool = False) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr("zof_neutral.conversation_browser.open_conversation_url", opener)
    return info, opened


def test_a_server_with_an_admin_starts_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _info, opened = _first_run(monkeypatch, [False])
    assert cli._await_first_admin(_LOCAL, non_interactive=False, no_open=False) is False
    assert opened == []


def test_first_run_opens_create_admin_and_waits_for_the_person(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    info, opened = _first_run(monkeypatch, [True, True, True, False])
    assert cli._await_first_admin(_LOCAL, non_interactive=False, no_open=False) is True
    assert opened == [_LOCAL]
    assert info.calls == 4
    assert "Create your admin account" in capsys.readouterr().out


def test_first_run_with_no_open_names_the_address_and_waits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _info, opened = _first_run(monkeypatch, [True, False])
    assert cli._await_first_admin(_LOCAL, non_interactive=False, no_open=True) is False
    assert opened == []
    assert _LOCAL in capsys.readouterr().out


def test_first_run_without_a_terminal_still_waits_for_the_browser(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The admin is made in the browser, so a shell without a terminal (a coding agent's,
    # or `start --no-open` piped to a log) carries on once it's done, as the README says.
    _info, opened = _first_run(monkeypatch, [True, True, False], tty=False)
    assert cli._await_first_admin(_LOCAL, non_interactive=False, no_open=True) is False
    assert opened == []
    assert _LOCAL in capsys.readouterr().out


def test_first_run_non_interactive_says_what_to_do(monkeypatch: pytest.MonkeyPatch) -> None:
    _info, opened = _first_run(monkeypatch, [True])
    with pytest.raises(cli.click.ClickException, match="create the admin") as raised:
        cli._await_first_admin(_LOCAL, non_interactive=True, no_open=False)
    assert _LOCAL in raised.value.message
    assert suppresses_recovery_hint(raised.value)
    assert opened == []


def test_an_unreadable_server_is_left_to_the_usual_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _info, opened = _first_run(monkeypatch, [httpx.ConnectError("refused")])
    assert cli._await_first_admin(_LOCAL, non_interactive=False, no_open=False) is False
    assert opened == []


def test_a_first_run_nobody_finishes_stops_with_the_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _info, _opened = _first_run(monkeypatch, [True])
    ticks = iter(range(0, 100_000, 60))
    monkeypatch.setattr(cli.time, "monotonic", lambda: float(next(ticks)))
    with pytest.raises(cli.click.ClickException, match="create the admin"):
        cli._await_first_admin(_LOCAL, non_interactive=False, no_open=False)


def _start(
    monkeypatch: pytest.MonkeyPatch,
    *,
    running: str | None,
    needs_admin: list[bool],
    spawns: list[Exception | None],
) -> tuple[list[bool], list[str]]:
    spawned: list[bool] = []
    waited: list[str] = []

    def spawn(server: str | None, *, no_open: bool, **_kwargs: object) -> None:
        spawned.append(no_open)
        failure = spawns[len(spawned) - 1]
        if failure is not None:
            raise failure

    def wait(url: str, *, non_interactive: bool, no_open: bool) -> bool:
        if not needs_admin[0]:
            return False
        waited.append(url)
        needs_admin[:] = [False]
        return True

    monkeypatch.setattr(cli, "_spawn_background_host", spawn)
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: running)
    monkeypatch.setattr(cli, "_needs_first_admin", lambda url: needs_admin[0])
    monkeypatch.setattr(cli, "_await_first_admin", wait)
    monkeypatch.delenv("ZOF_NEUTRAL_ACCOUNTS_AUTO_OPEN", raising=False)
    return spawned, waited


def _run(server: str | None = None) -> None:
    cli._run_background_host(
        server, stop_command="stop", non_interactive=False, no_open=False, open_in_desktop=False
    )


def test_a_first_start_waits_for_the_admin_then_starts_the_host_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned, waited = _start(
        monkeypatch,
        running=_LOCAL,
        needs_admin=[True],
        spawns=[cli.click.ClickException("host exited"), None],
    )
    # The server isn't up before the daemon starts it, so the first host can't sign in.
    monkeypatch.setattr(cli, "local_server_url_if_healthy", iter([None, _LOCAL]).__next__)
    cli._host_http_headers_cache[(_LOCAL, "host")] = {}
    _run()
    assert waited == [_LOCAL]
    # Headers cached before the admin existed carry no sign-in.
    assert cli._host_http_headers_cache == {}
    # The Create-admin page is already open and signed in, so nothing opens again.
    assert spawned == [False, True]
    assert cli.os.environ["ZOF_NEUTRAL_ACCOUNTS_AUTO_OPEN"] == "0"


def test_a_running_server_without_an_admin_is_set_up_before_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned, waited = _start(monkeypatch, running=_LOCAL, needs_admin=[True], spawns=[None])
    _run()
    assert waited == [_LOCAL]
    assert spawned == [True]


def test_another_failure_is_reported_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = cli.click.ClickException("host exited")
    spawned, waited = _start(monkeypatch, running=_LOCAL, needs_admin=[False], spawns=[failure])
    with pytest.raises(cli.click.ClickException, match="host exited"):
        _run()
    assert waited == []
    assert spawned == [False]


def test_a_server_elsewhere_never_waits_for_a_local_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = cli.click.ClickException("host exited")
    _spawned, waited = _start(monkeypatch, running=_LOCAL, needs_admin=[True], spawns=[failure])
    with pytest.raises(cli.click.ClickException, match="host exited"):
        _run("https://neutral.example.com")
    assert waited == []
