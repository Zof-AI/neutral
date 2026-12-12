"""This server's Zof instance credential: stored encrypted, used as the bearer, never leaked."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

from tests.server.test_credential_store import _FakeCipher
from zof_neutral.db.db_models import workspace_scope
from zof_neutral.db.utils import get_or_create_engine
from zof_neutral.host.connect import RUNNER_ENV_PASSTHROUGH_ENV_VAR, _build_runner_env
from zof_neutral.process_logging import RedactingLogFormatter, redact_log_text
from zof_neutral.server import zof_instance_credential as instance
from zof_neutral.server import zof_repository_binding, zof_status
from zof_neutral.server.zof_instance_credential import (
    InstanceCredentialStore,
    InvalidInstanceCredential,
    control_plane_bearer,
)
from zof_neutral.server.zof_repository_binding import (
    ControlPlaneRepositories,
    CouldntCheck,
    FixedRepositories,
    lookup_from_env,
)
from zof_neutral.server.zof_status import ZofStatus, workspace_status
from zof_neutral.stores.credential_store.secret_cipher import (
    CREDENTIAL_CIPHER_ENV_VAR,
    CREDENTIAL_KMS_KEY_ENV_VAR,
)

FIRST = "zni_" + "a1B-" * 10 + "c3D"
SECOND = "zni_" + "x9Y8" * 10 + "z7W"
SHARED = "shared-control-plane-token"
CONNECTED = {"schema_version": 1, "workspace_id": "17", "company_id": "company-a"}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (
        "ZOF_CONTROL_PLANE_URL",
        "ZOF_CONTROL_PLANE_TOKEN",
        "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL",
        "ZOF_CONSOLE_ORIGIN",
        CREDENTIAL_CIPHER_ENV_VAR,
        CREDENTIAL_KMS_KEY_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)
    zof_status.clear_cache()
    zof_repository_binding.clear_cache()
    instance.configure(None)
    yield
    instance.configure(None)


def _store(db_uri: str, key: str = "test-key") -> InstanceCredentialStore:
    return InstanceCredentialStore(db_uri, _FakeCipher(key))


def _rows(db_uri: str) -> list[tuple[str, str]]:
    with get_or_create_engine(db_uri).connect() as connection:
        return [
            (row.user_id, row.secret_enc)
            for row in connection.execute(
                sa.text(
                    "SELECT user_id, secret_enc FROM connections "
                    "WHERE provider = 'zof-neutral-instance'"
                )
            )
        ]


# Store and load


def test_round_trip_is_encrypted_at_rest(db_uri: str) -> None:
    store = _store(db_uri)
    store.save(FIRST)
    assert store.load() == FIRST
    [(owner, secret_enc)] = _rows(db_uri)
    assert owner == "__server__"
    assert FIRST not in secret_enc


def test_one_server_level_row_whatever_the_workspace(db_uri: str) -> None:
    store = _store(db_uri)
    with workspace_scope(17):
        store.save(FIRST)
    with workspace_scope(18):
        assert store.load() == FIRST


def test_rotation_replaces_the_stored_credential(db_uri: str) -> None:
    store = _store(db_uri)
    store.save(FIRST)
    store.save(SECOND)
    assert store.load() == SECOND
    assert len(_rows(db_uri)) == 1


def test_delete_removes_it(db_uri: str) -> None:
    store = _store(db_uri)
    store.save(FIRST)
    assert store.delete() is True
    assert store.load() is None
    assert store.delete() is False


@pytest.mark.parametrize("value", ["", "zni_short", FIRST + "x", "zof_" + FIRST[4:], f" {FIRST}"])
def test_refuses_a_value_that_is_not_a_credential(db_uri: str, value: str) -> None:
    with pytest.raises(InvalidInstanceCredential) as raised:
        _store(db_uri).save(value)
    assert value.strip() == "" or value.strip() not in str(raised.value)
    assert _rows(db_uri) == []


# Missing or unreadable: unknown, never connected


def test_nothing_stored_reads_as_none(db_uri: str) -> None:
    assert _store(db_uri).load() is None


def test_unreadable_copy_reads_as_none_without_logging_it(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    _store(db_uri, key="old-key").save(FIRST)
    caplog.set_level(logging.DEBUG)
    assert _store(db_uri, key="new-key").load() is None
    assert "can't be read" in caplog.text
    assert FIRST not in caplog.text


def test_no_cipher_means_no_store(db_uri: str) -> None:
    assert instance.build_instance_credential_store(db_uri) is None


async def test_no_credential_anywhere_is_not_configured_never_connected(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    instance.configure(_store(db_uri))
    assert control_plane_bearer() is None
    lookup = lookup_from_env()
    assert isinstance(lookup, FixedRepositories)
    assert lookup.problem == CouldntCheck("not_configured")
    assert await workspace_status() == ZofStatus(connected=False, reason="not_configured")


def test_a_bad_override_never_falls_back(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(db_uri)
    store.save(FIRST)
    instance.configure(store)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", SHARED)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", "zni_not-a-real-one")
    caplog.set_level(logging.DEBUG)
    assert control_plane_bearer() is None
    assert "zni_not-a-real-one" not in caplog.text


# The bearer


def test_override_then_stored_then_shared(monkeypatch: pytest.MonkeyPatch, db_uri: str) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", SHARED)
    assert control_plane_bearer() == SHARED
    store = _store(db_uri)
    store.save(FIRST)
    instance.configure(store)
    assert control_plane_bearer() == FIRST
    monkeypatch.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", SECOND)
    assert control_plane_bearer() == SECOND


async def test_status_read_sends_the_stored_credential_and_never_returns_it(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", SHARED)
    store = _store(db_uri)
    store.save(FIRST)
    instance.configure(store)
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json=CONNECTED)

    lookup = lookup_from_env()
    assert isinstance(lookup, ControlPlaneRepositories)
    assert FIRST not in repr(lookup) and FIRST not in repr(store)
    lookup.transport = httpx.MockTransport(handle)
    caplog.set_level(logging.DEBUG)
    with workspace_scope(17):
        status = await workspace_status(lookup)
    assert seen == [f"Bearer {FIRST}"]
    assert status.connected is True
    assert FIRST not in status.model_dump_json()
    assert FIRST not in caplog.text


async def test_save_and_forget_apply_in_this_process(db_uri: str) -> None:
    instance.configure(_store(db_uri))
    await instance.save_instance_credential(FIRST)
    assert control_plane_bearer() == FIRST
    await instance.save_instance_credential(SECOND)
    assert control_plane_bearer() == SECOND
    assert await instance.forget_instance_credential() is True
    assert control_plane_bearer() is None


async def test_rotation_by_another_process_applies_after_a_reread(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    store = _store(db_uri)
    store.save(FIRST)
    instance.configure(store)
    _store(db_uri).save(SECOND)
    assert control_plane_bearer() == FIRST
    clock = [instance.time.monotonic() + 61]
    monkeypatch.setattr(instance.time, "monotonic", lambda: clock[0])
    assert control_plane_bearer() == FIRST  # served while the reread runs
    assert instance._refresh is not None
    await instance._refresh
    assert control_plane_bearer() == SECOND


async def test_saving_without_a_store_says_so() -> None:
    with pytest.raises(RuntimeError, match="credential_store_not_configured"):
        await instance.save_instance_credential(FIRST)
    assert await instance.forget_instance_credential() is False


# Never leaked: harness and runner env, argv, logs


def test_runner_env_never_carries_the_credential(tmp_path: Path) -> None:
    host_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL": FIRST,
        "ZOF_CONTROL_PLANE_TOKEN": SHARED,
        "COPIED_BY_HAND": FIRST,
        RUNNER_ENV_PASSTHROUGH_ENV_VAR: (
            "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL,ZOF_CONTROL_PLANE_TOKEN,COPIED_BY_HAND"
        ),
    }
    env = _build_runner_env(
        host_env,
        server_url="http://server.example.test",
        runner_id="runner_abc",
        binding_token="binding",
        workspace=str(tmp_path),
        parent_pid=42,
        session_env={"SESSION_COPY": f"prefix {SECOND}", "SESSION_OK": "1"},
    )
    assert env["SESSION_OK"] == "1"
    for name in (
        "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL",
        "ZOF_CONTROL_PLANE_TOKEN",
        "COPIED_BY_HAND",
        "SESSION_COPY",
    ):
        assert name not in env
    assert "SESSION_COPY" not in env.get("ZOF_NEUTRAL_RUNNER_SESSION_ENV_NAMES", "")

    # Launch a process with that env, as the host launches a runner and its harness.
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os, sys; print(json.dumps([dict(os.environ), sys.argv]))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    child_env, child_args = json.loads(child.stdout)
    seen = json.dumps(child_env) + json.dumps(child_args)
    for secret in (FIRST, SECOND, SHARED):
        assert secret not in seen
    assert not any(key.startswith("GIT_CONFIG") for key in child_env)


def test_logs_redact_the_credential() -> None:
    assert FIRST not in redact_log_text(f"calling the control plane with {FIRST} failed")
    record = logging.LogRecord(
        "zof-neutral", logging.WARNING, __file__, 1, "bearer was %s", (FIRST,), None
    )
    assert FIRST not in RedactingLogFormatter(use_colors=False).format(record)
