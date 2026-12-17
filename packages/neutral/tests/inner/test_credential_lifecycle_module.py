from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import zof_neutral
from zof_neutral.inner import credential_lifecycle, model_auth, model_credential
from zof_neutral.inner.credential_lifecycle import CredentialLifecycle, CredentialUnavailableError


def test_model_credential_re_exports_the_same_objects() -> None:
    assert model_credential.CredentialLifecycle is credential_lifecycle.CredentialLifecycle
    assert model_credential._Credential is credential_lifecycle._Credential
    assert model_credential._authoritative_expiry is credential_lifecycle._authoritative_expiry
    assert (
        model_credential.CredentialUnavailableError
        is credential_lifecycle.CredentialUnavailableError
    )


def test_credential_repr_never_shows_the_token() -> None:
    credential = credential_lifecycle._Credential(token="sk-test-NOTREAL-value", expires_at=1.0)
    assert "NOTREAL" not in repr(credential)
    assert "NOTREAL" not in str(credential)


def test_provider_auth_required_is_a_credential_unavailable_error() -> None:
    assert issubclass(model_auth.ProviderAuthRequired, CredentialUnavailableError)
    assert issubclass(model_auth.ProviderAuthRequired, RuntimeError)


_SOURCE_ROOT = str(Path(zof_neutral.__file__).resolve().parent.parent)


def _modules_after(statement: str) -> set[str]:
    # -I drops the working directory, so point at this checkout's code explicitly.
    script = (
        f"import sys\nsys.path.insert(0, {_SOURCE_ROOT!r})\n{statement}\n"
        "import json\nprint(json.dumps(sorted(sys.modules)))"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, check=True
    )
    return set(json.loads(completed.stdout.strip().splitlines()[-1]))


def test_import_is_stdlib_only() -> None:
    baseline = _modules_after("pass")
    statement = (
        "import zof_neutral.inner.credential_lifecycle as module\n"
        f"assert module.__file__.startswith({_SOURCE_ROOT!r})"
    )
    loaded = _modules_after(statement) - baseline
    own = {
        "zof_neutral",
        "zof_neutral._moved_modules",
        "zof_neutral.inner",
        "zof_neutral.inner.credential_lifecycle",
    }
    foreign = sorted(
        name for name in loaded - own if name.split(".", 1)[0] not in sys.stdlib_module_names
    )
    assert foreign == []


async def test_a_plain_unavailable_error_keeps_the_refresh_loop_alive() -> None:
    now = 1_000.0
    calls = 0
    second_success = asyncio.Event()

    def clock() -> float:
        return now

    async def sleep(delay: float) -> None:
        nonlocal now
        now += max(delay, 0.001)
        await asyncio.sleep(0)

    async def helper() -> str:
        nonlocal calls
        calls += 1
        if calls in (2, 3):
            raise RuntimeError("source down")
        if calls >= 4:
            second_success.set()
        return f"opaque-{calls}"

    lifecycle = CredentialLifecycle(
        helper=helper,
        auth_required=lambda: CredentialUnavailableError("credential unavailable"),
        max_cache_age_s=60.0,
        refresh_skew_s=10.0,
        min_refresh_interval_s=2.0,
        backoff_base_s=2.0,
        backoff_max_s=30.0,
        clock=clock,
        sleep=sleep,
    )
    await lifecycle.start()
    await asyncio.wait_for(second_success.wait(), timeout=5)

    task = lifecycle.refresh_task
    assert task is not None
    assert not task.done()
    assert calls >= 4
    await lifecycle.close()
