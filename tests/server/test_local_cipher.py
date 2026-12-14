"""The local file-key cipher, and the loopback default that turns it on for a local install."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from zof_neutral.stores.credential_store.local_cipher import (
    CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR,
    OAUTH_STATE_SECRET_ENV_VAR,
    LocalSecretCipher,
    apply_local_cipher_default,
    apply_local_oauth_state_default,
    build_local_secret_cipher,
)
from zof_neutral.stores.credential_store.secret_cipher import (
    CREDENTIAL_CIPHER_ENV_VAR,
    CREDENTIAL_KMS_KEY_ENV_VAR,
    KmsSecretCipher,
    build_secret_cipher,
)

CTX_ALICE = {"workspace_id": "0", "user_id": "alice", "provider": "mcp-x", "account_id": ""}
CTX_BOB = {"workspace_id": "0", "user_id": "bob", "provider": "mcp-x", "account_id": ""}

_BACKEND_ENV = (
    CREDENTIAL_CIPHER_ENV_VAR,
    CREDENTIAL_KMS_KEY_ENV_VAR,
    CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR,
    "ZOF_NEUTRAL_CREDENTIAL_VAULT_KEY",
    "ZOF_NEUTRAL_CREDENTIAL_AZURE_KEY_ID",
)


@pytest.fixture(autouse=True)
def _no_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    # setenv first so monkeypatch restores "unset" after the code under test sets them.
    for name in _BACKEND_ENV:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def _cipher(tmp_path: Path) -> LocalSecretCipher:
    return LocalSecretCipher.from_key_file(tmp_path / "credential-key")


def test_roundtrip_and_context_binding(tmp_path: Path) -> None:
    cipher = _cipher(tmp_path)
    blob = cipher.encrypt("token-value", context=CTX_ALICE)
    assert "token-value" not in blob
    assert cipher.decrypt(blob, context=CTX_ALICE) == "token-value"
    # Another user's identity never opens Alice's secret: it reads as "reconnect".
    assert cipher.decrypt(blob, context=CTX_BOB) is None


def test_corrupt_ciphertext_reads_as_reconnect(tmp_path: Path) -> None:
    cipher = _cipher(tmp_path)
    blob = cipher.encrypt("v", context=CTX_ALICE)
    assert cipher.decrypt(blob[:-4] + "AAAA", context=CTX_ALICE) is None
    prefix, fingerprint, _ = blob.split(":")
    assert cipher.decrypt(f"{prefix}:{fingerprint}:!!", context=CTX_ALICE) is None


def test_key_file_is_private_and_reused(tmp_path: Path) -> None:
    path = tmp_path / "data" / "credential-key"
    first = LocalSecretCipher.from_key_file(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    blob = first.encrypt("v", context=CTX_ALICE)
    assert LocalSecretCipher.from_key_file(path).decrypt(blob, context=CTX_ALICE) == "v"


def test_replaced_key_file_raises_instead_of_reading_as_disconnected(tmp_path: Path) -> None:
    path = tmp_path / "credential-key"
    blob = LocalSecretCipher.from_key_file(path).encrypt("v", context=CTX_ALICE)
    path.unlink()
    with pytest.raises(ValueError, match="different local key"):
        LocalSecretCipher.from_key_file(path).decrypt(blob, context=CTX_ALICE)


def test_unreadable_key_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "credential-key"
    path.write_text("not a key\n")
    with pytest.raises(ValueError, match="not a 256-bit key"):
        LocalSecretCipher.from_key_file(path)


def test_other_backend_envelopes_are_refused_both_ways(tmp_path: Path) -> None:
    local = _cipher(tmp_path)
    with pytest.raises(ValueError, match="different encryption backend"):
        local.decrypt("osazure1:abc", context=CTX_ALICE)
    with pytest.raises(ValueError, match="different encryption backend"):
        local.decrypt("YmxvYg==", context=CTX_ALICE)
    local_blob = local.encrypt("v", context=CTX_ALICE)
    with pytest.raises(ValueError, match="different encryption backend"):
        KmsSecretCipher("k", client=object()).decrypt(local_blob, context=CTX_ALICE)


def test_builder_is_off_without_key_file(tmp_path: Path) -> None:
    assert build_local_secret_cipher() is None
    assert build_secret_cipher() is None


def test_explicit_local_selector_needs_its_key_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "local")
    with pytest.raises(ValueError, match="key is unset"):
        build_secret_cipher()


def test_selector_picks_local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "local")
    monkeypatch.setenv(CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR, str(tmp_path / "k"))
    assert isinstance(build_secret_cipher(), LocalSecretCipher)


def test_loopback_server_without_backend_gets_the_local_key(tmp_path: Path) -> None:
    assert apply_local_cipher_default("127.0.0.1", tmp_path) is True
    assert os.environ[CREDENTIAL_CIPHER_ENV_VAR] == "local"
    assert os.environ[CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR] == str(tmp_path / "credential-key")
    assert isinstance(build_secret_cipher(), LocalSecretCipher)


@pytest.mark.parametrize("host", ["0.0.0.0", "10.0.0.5", "::"])
def test_shared_server_stays_off_without_a_backend(tmp_path: Path, host: str) -> None:
    assert apply_local_cipher_default(host, tmp_path) is False
    assert build_secret_cipher() is None


def test_configured_backend_wins_on_loopback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "alias/x")
    assert apply_local_cipher_default("127.0.0.1", tmp_path) is False
    assert CREDENTIAL_CIPHER_ENV_VAR not in os.environ
    assert isinstance(build_secret_cipher(), KmsSecretCipher)


def test_explicit_local_on_shared_server_keeps_key_beside_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "local")
    assert apply_local_cipher_default("0.0.0.0", tmp_path) is True
    assert os.environ[CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR] == str(tmp_path / "credential-key")


def test_invalid_backend_config_is_left_for_startup_to_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "nope")
    assert apply_local_cipher_default("127.0.0.1", tmp_path) is False
    assert os.environ[CREDENTIAL_CIPHER_ENV_VAR] == "nope"


def test_loopback_server_gets_a_persistent_oauth_state_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(OAUTH_STATE_SECRET_ENV_VAR, "")
    monkeypatch.delenv(OAUTH_STATE_SECRET_ENV_VAR)
    apply_local_oauth_state_default("127.0.0.1", tmp_path)
    first = os.environ[OAUTH_STATE_SECRET_ENV_VAR]
    assert len(first) >= 32
    assert stat.S_IMODE((tmp_path / "mcp-oauth-state-secret").stat().st_mode) == 0o600
    monkeypatch.delenv(OAUTH_STATE_SECRET_ENV_VAR)
    apply_local_oauth_state_default("127.0.0.1", tmp_path)
    assert os.environ[OAUTH_STATE_SECRET_ENV_VAR] == first


def test_oauth_state_secret_is_not_minted_for_a_shared_server_or_over_an_operator_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(OAUTH_STATE_SECRET_ENV_VAR, "")
    monkeypatch.delenv(OAUTH_STATE_SECRET_ENV_VAR)
    apply_local_oauth_state_default("0.0.0.0", tmp_path)
    assert OAUTH_STATE_SECRET_ENV_VAR not in os.environ
    monkeypatch.setenv(OAUTH_STATE_SECRET_ENV_VAR, "operator-value-" + "x" * 32)
    apply_local_oauth_state_default("127.0.0.1", tmp_path)
    assert os.environ[OAUTH_STATE_SECRET_ENV_VAR] == "operator-value-" + "x" * 32
    assert not (tmp_path / "mcp-oauth-state-secret").exists()


def test_a_key_file_alone_is_never_picked_up_silently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR, str(tmp_path / "k"))
    assert build_secret_cipher() is None
    assert not (tmp_path / "k").exists()


def test_a_shared_key_file_is_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "credential-key"
    LocalSecretCipher.from_key_file(path)
    path.chmod(0o644)
    LocalSecretCipher.from_key_file(path)
    assert "readable by other users" in caplog.text


def test_no_temp_files_are_left_behind(tmp_path: Path) -> None:
    LocalSecretCipher.from_key_file(tmp_path / "credential-key")
    apply_local_oauth_state_default("127.0.0.1", tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "credential-key",
        "mcp-oauth-state-secret",
    ]


def test_files_are_created_without_hard_links_or_fchmod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Python 3.12 on Windows has no os.fchmod, and some mounts have no hard links.
    monkeypatch.delattr(os, "fchmod", raising=False)

    def no_links(src: object, dst: object) -> None:
        raise OSError("hard links are not supported")

    monkeypatch.setattr(os, "link", no_links)
    path = tmp_path / "credential-key"
    blob = LocalSecretCipher.from_key_file(path).encrypt("v", context=CTX_ALICE)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert LocalSecretCipher.from_key_file(path).decrypt(blob, context=CTX_ALICE) == "v"
    assert [p.name for p in tmp_path.iterdir()] == ["credential-key"]
