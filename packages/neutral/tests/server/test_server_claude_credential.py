"""The server's own Claude credential: set by reference, used when a person saved no key."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from zof_neutral.server.claude_key import (
    ServerClaudeCredential,
    claude_credential_resolver,
    parse_server_claude,
)
from zof_neutral.server.managed_hosts import parse_sandbox_config

API_KEY = "sk-ant-api03-SERVER-fake-claude-key-000111222333"
OAUTH_TOKEN = "sk-ant-oat01-SERVER-fake-subscription-token-000111222333"
PERSON_KEY = "sk-ant-api03-PERSON-fake-claude-key-000111222333"


def test_unset_means_no_server_credential() -> None:
    assert parse_server_claude(None) is None


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ({"api_key_ref": "env:SERVER_CLAUDE_KEY"}, "api_key"),
        ({"oauth_token_ref": "env:CLAUDE_CODE_OAUTH_TOKEN"}, "subscription_token"),
        ({"oauth_token_ref": "file:/run/secrets/claude"}, "subscription_token"),
        ({"api_key_ref": "keychain:anthropic"}, "api_key"),
    ],
)
def test_one_reference_names_the_kind(raw: dict[str, object], kind: str) -> None:
    parsed = parse_server_claude(raw)
    assert parsed is not None and parsed.kind == kind


@pytest.mark.parametrize(
    "raw",
    [
        "env:X",
        {},
        {"api_key_ref": "env:A", "oauth_token_ref": "env:B"},
        # A literal value would put the secret in the config file.
        {"api_key_ref": API_KEY},
        {"oauth_token_ref": "$CLAUDE_CODE_OAUTH_TOKEN"},
        {"api_key": API_KEY},
        {"api_key_ref": "env:"},
        {"api_key_ref": 3},
    ],
)
def test_a_malformed_block_stops_startup_without_quoting_a_value(raw: object) -> None:
    with pytest.raises(ValueError) as caught:
        parse_server_claude(raw)
    assert API_KEY not in str(caught.value)


def test_the_sandbox_section_carries_it_for_every_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = parse_sandbox_config(
        {
            "server_url": "https://neutral.example",
            "claude": {"oauth_token_ref": "env:CLAUDE_CODE_OAUTH_TOKEN"},
            "providers": [{"provider": "docker"}, {"provider": "kubernetes"}],
        }
    )
    assert deployment is not None
    assert deployment.server_claude == ServerClaudeCredential(
        "subscription_token", "env:CLAUDE_CODE_OAUTH_TOKEN"
    )
    single = parse_sandbox_config(
        {
            "server_url": "https://neutral.example",
            "provider": "docker",
            "claude": {"api_key_ref": "env:SERVER_CLAUDE_KEY"},
        }
    )
    assert single is not None and single.server_claude is not None
    assert single.server_claude.kind == "api_key"


def test_refs_resolve_from_env_and_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SERVER_CLAUDE_KEY", API_KEY)
    assert ServerClaudeCredential("api_key", "env:SERVER_CLAUDE_KEY").resolve() == API_KEY
    secret = tmp_path / "token"
    secret.write_text(OAUTH_TOKEN + "\n")
    assert ServerClaudeCredential("subscription_token", f"file:{secret}").resolve() == OAUTH_TOKEN


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        # Each kind must hold what it says, so the header shape is never a guess.
        ("api_key", OAUTH_TOKEN),
        ("subscription_token", API_KEY),
        ("api_key", "short"),
    ],
)
def test_a_value_of_the_wrong_kind_fails_closed_without_logging_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str, value: str
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("SERVER_CLAUDE_KEY", value)
    credential = ServerClaudeCredential(kind, "env:SERVER_CLAUDE_KEY")  # type: ignore[arg-type]
    assert credential.resolve() is None
    assert value not in caplog.text
    assert "sandbox.claude" in caplog.text


def test_an_unset_or_unreadable_ref_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("SERVER_CLAUDE_KEY", raising=False)
    assert ServerClaudeCredential("api_key", "env:SERVER_CLAUDE_KEY").resolve() is None
    missing = tmp_path / "missing"
    assert ServerClaudeCredential("subscription_token", f"file:{missing}").resolve() is None


def test_a_persons_own_key_wins_then_the_server_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH_TOKEN)
    people = {"alice@example.com": PERSON_KEY}
    resolve = claude_credential_resolver(
        lambda user: {"api_key": people[user]} if user in people else None,
        ServerClaudeCredential("subscription_token", "env:CLAUDE_CODE_OAUTH_TOKEN"),
    )
    assert resolve is not None
    assert resolve("alice@example.com") == {"api_key": PERSON_KEY}
    assert resolve("bob@example.com") == {"api_key": OAUTH_TOKEN}


def test_a_failing_key_store_fails_closed_instead_of_using_the_server_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alice may have a saved key; the server's credential must not silently stand in for it.
    monkeypatch.setenv("SERVER_CLAUDE_KEY", API_KEY)

    def broken(_user: str) -> None:
        raise RuntimeError("store down")

    resolve = claude_credential_resolver(
        broken, ServerClaudeCredential("api_key", "env:SERVER_CLAUDE_KEY")
    )
    assert resolve is not None
    with pytest.raises(RuntimeError):
        resolve("alice@example.com")


def test_with_neither_there_is_no_resolver_or_no_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert claude_credential_resolver(None, None) is None
    only_people = claude_credential_resolver(lambda _user: None, None)
    assert only_people is not None and only_people("bob@example.com") is None
    monkeypatch.delenv("SERVER_CLAUDE_KEY", raising=False)
    unset = claude_credential_resolver(
        None, ServerClaudeCredential("api_key", "env:SERVER_CLAUDE_KEY")
    )
    assert unset is not None and unset("bob@example.com") is None
