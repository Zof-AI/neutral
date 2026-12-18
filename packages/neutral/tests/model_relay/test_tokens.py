from __future__ import annotations

import base64
import hashlib
import itertools
from collections.abc import Callable

import pytest

from zof_neutral.model_relay.codes import RefusalCode
from zof_neutral.model_relay.tokens import (
    TOKEN_HARD_MAX_S,
    TOKEN_IDLE_S,
    SessionEntry,
    TokenTable,
    hash_token,
    issue_token,
    token_id_for,
)

_MODELS = frozenset({"deploy-a"})


def _counter_bytes() -> Callable[[int], bytes]:
    counter = itertools.count(1)
    return lambda size: next(counter).to_bytes(size, "big")


def test_issue_is_prefixed_urlsafe_base64_of_32_bytes() -> None:
    token = issue_token(lambda size: b"\xfb" * size)
    assert token.startswith("zrt_")
    body = token.removeprefix("zrt_")
    assert len(body) == 43
    assert base64.urlsafe_b64decode(body + "=") == b"\xfb" * 32


def test_hash_and_token_id() -> None:
    token = issue_token(_counter_bytes())
    digest = hashlib.sha256(token.encode()).hexdigest()
    assert hash_token(token) == digest
    assert token_id_for(digest) == digest[:8]


def test_table_stores_only_the_hash() -> None:
    table = TokenTable()
    issued = table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=_counter_bytes())
    assert table.token_hashes() == frozenset({hash_token(issued.token)})
    assert issued.token not in repr(table.entries())
    assert issued.token not in repr(issued)
    assert issued.token_id == token_id_for(hash_token(issued.token))


def test_fresh_table_knows_no_token() -> None:
    token = issue_token(_counter_bytes())
    assert TokenTable().lookup(token, now=0.0) == RefusalCode.RELAY_TOKEN_UNKNOWN


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "zrt_",
        "zrt_short",
        "Bearer zrt_x",
        "zrt_" + "a" * 42,
        "zrt_" + "a" * 44,
        "zrt_" + "!" * 43,
        "xyz_" + "a" * 43,
    ],
)
def test_wrong_format_is_malformed(bad: str) -> None:
    assert TokenTable().lookup(bad, now=0.0) == RefusalCode.RELAY_TOKEN_MALFORMED


def test_live_lookup_returns_entry() -> None:
    table = TokenTable()
    issued = table.add("s-1", "codex", _MODELS, now=100.0, random_bytes=_counter_bytes())
    entry = table.lookup(issued.token, now=101.0)
    assert isinstance(entry, SessionEntry)
    assert entry.session_id == "s-1"
    assert entry.harness == "codex"
    assert entry.models == _MODELS


def test_revoked_and_revoke_twice() -> None:
    table = TokenTable()
    issued = table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=_counter_bytes())
    table.revoke_token(issued.token)
    table.revoke_token(issued.token)
    assert table.lookup(issued.token, now=1.0) == RefusalCode.RELAY_TOKEN_REVOKED
    table.revoke_token("zrt_not-a-real-token")


def test_idle_expiry_counts_from_last_use() -> None:
    table = TokenTable()
    issued = table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=_counter_bytes())
    entry = table.lookup(issued.token, now=TOKEN_IDLE_S)
    assert isinstance(entry, SessionEntry)
    table.touch(entry.token_hash, now=TOKEN_IDLE_S)
    assert isinstance(table.lookup(issued.token, now=2 * TOKEN_IDLE_S), SessionEntry)
    assert table.lookup(issued.token, now=2 * TOKEN_IDLE_S + 1) == RefusalCode.RELAY_TOKEN_EXPIRED


def test_hard_expiry_even_when_used() -> None:
    table = TokenTable()
    issued = table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=_counter_bytes())
    now = 0.0
    while now < TOKEN_HARD_MAX_S:
        now += TOKEN_IDLE_S - 1
        entry = table.lookup(issued.token, now=min(now, TOKEN_HARD_MAX_S))
        assert isinstance(entry, SessionEntry)
        table.touch(entry.token_hash, now=min(now, TOKEN_HARD_MAX_S))
    assert table.lookup(issued.token, now=TOKEN_HARD_MAX_S + 1) == RefusalCode.RELAY_TOKEN_EXPIRED


def test_revoke_session_revokes_every_token_of_it() -> None:
    table = TokenTable()
    rng = _counter_bytes()
    first = table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=rng)
    other = table.add("s-2", "pi", _MODELS, now=0.0, random_bytes=rng)
    assert table.revoke_session("s-1") is True
    assert table.revoke_session("s-1") is False
    assert table.lookup(first.token, now=1.0) == RefusalCode.RELAY_TOKEN_REVOKED
    assert isinstance(table.lookup(other.token, now=1.0), SessionEntry)


def test_registering_a_live_session_again_replaces_its_token() -> None:
    table = TokenTable()
    rng = _counter_bytes()
    old = table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=rng)
    new = table.add("s-1", "codex", _MODELS, now=5.0, random_bytes=rng)
    assert old.token != new.token
    assert table.lookup(old.token, now=6.0) == RefusalCode.RELAY_TOKEN_REVOKED
    assert isinstance(table.lookup(new.token, now=6.0), SessionEntry)
    assert table.live_count(now=6.0) == 1


def test_live_count_skips_revoked_and_expired() -> None:
    table = TokenTable()
    rng = _counter_bytes()
    table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=rng)
    table.add("s-2", "codex", _MODELS, now=0.0, random_bytes=rng)
    table.add("s-3", "codex", _MODELS, now=TOKEN_IDLE_S, random_bytes=rng)
    table.revoke_session("s-2")
    assert table.live_count(now=TOKEN_IDLE_S) == 2
    assert table.live_count(now=TOKEN_IDLE_S + 1) == 1
    assert table.seconds_until_next_expiry(now=TOKEN_IDLE_S - 5) == pytest.approx(5.0)


def test_retained_revoked_entries_are_bounded() -> None:
    table = TokenTable(max_retained=4)
    rng = _counter_bytes()
    for index in range(10):
        table.add("s-1", "codex", _MODELS, now=float(index), random_bytes=rng)
    assert len(table.token_hashes()) <= 5
    assert table.live_count(now=10.0) == 1


def test_duplicate_random_bytes_never_reuse_a_token() -> None:
    table = TokenTable()
    table.add("s-1", "codex", _MODELS, now=0.0, random_bytes=lambda size: b"\x01" * size)
    with pytest.raises(ValueError, match="collision"):
        table.add("s-2", "codex", _MODELS, now=0.0, random_bytes=lambda size: b"\x01" * size)
