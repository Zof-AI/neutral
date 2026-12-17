"""Resume with no runner gives one answer that holds whether or not the session ever ran."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.routes.sessions import routes_events


def _conv(**fields: Any) -> SimpleNamespace:
    base = {"id": "conv_1", "runner_id": None, "host_id": None, "external_session_id": None}
    return SimpleNamespace(**{**base, **fields})


async def _recover(monkeypatch: pytest.MonkeyPatch, conv: SimpleNamespace) -> ZofNeutralError:
    async def _nothing(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(routes_events, "require_session_scope", _nothing)
    monkeypatch.setattr(routes_events, "_get_runner_client", _nothing)
    monkeypatch.setattr(routes_events, "_raise_if_runner_on_another_replica", _nothing)
    monkeypatch.setattr(
        routes_events, "ensure_runner_connected", AsyncMock(return_value=(None, conv))
    )
    monkeypatch.setattr(
        routes_events,
        "_recover_side_chat_runner_via_source",
        AsyncMock(return_value=(None, conv)),
    )
    store = Mock(get_conversation=Mock(return_value=conv))
    with pytest.raises(ZofNeutralError) as raised:
        await routes_events._recover_retry_session(
            request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
            session_id=conv.id,
            conversation_store=store,
            runner_router=None,
            user_id=None,
            permission_store=None,
        )
    return raised.value


@pytest.mark.parametrize(
    "fields",
    [{}, {"runner_id": "runner-1"}, {"host_id": "host-1"}, {"external_session_id": "ext-1"}],
)
async def test_no_runner_says_connect_the_host_or_start_new(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, str]
) -> None:
    error = await _recover(monkeypatch, _conv(**fields))
    assert error.code == ErrorCode.RUNNER_UNAVAILABLE
    assert str(error) == (
        "No connected computer can run this session. Connect its host, or start a new session."
    )
