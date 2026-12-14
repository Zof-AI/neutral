from __future__ import annotations

import logging
import sys

import pytest

from zof_neutral.model_relay.redact import REDACTED, RedactingFilter, redact

_FAKE_RELAY_TOKEN = "zrt_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v"
_FAKE_JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ0ZXN0LXN1YmplY3QifQ.c2lnbmF0dXJlLWZha2UtdmFsdWU"
_FAKE_KEY = "sk-test-0123456789abcdefABCDEF"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"token {_FAKE_RELAY_TOKEN} used", _FAKE_RELAY_TOKEN),
        ("Authorization: Bearer opaque-credential-value", "opaque-credential-value"),
        (f"jwt={_FAKE_JWT}", _FAKE_JWT),
        ("api-key: 0123456789abcdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
        ("Api-Key=0123456789abcdef", "0123456789abcdef"),
        (f"key {_FAKE_KEY}", _FAKE_KEY),
        ("headers [('api-key', 'opaque0123456789')]", "opaque0123456789"),
        ('{"api-key": "opaque0123456789"}', "opaque0123456789"),
        (str([("Authorization", "Bearer opaque-credential-value")]), "opaque-credential-value"),
    ],
)
def test_redact_removes_secret_shapes(text: str, secret: str) -> None:
    out = redact(text)
    assert secret not in out
    assert REDACTED in out


def test_redact_keeps_plain_text() -> None:
    text = "session s-1 model zof-fast status 200 token_id 1a2b3c4d"
    assert redact(text) == text


def _record(msg: object, args: tuple[object, ...] | None) -> logging.LogRecord:
    return logging.LogRecord("relay", logging.INFO, __file__, 1, msg, args, None)


def test_filter_redacts_msg_and_args() -> None:
    record = _record("call with %s and %s", (_FAKE_RELAY_TOKEN, f"Bearer {_FAKE_JWT}"))
    assert RedactingFilter().filter(record) is True
    message = record.getMessage()
    assert _FAKE_RELAY_TOKEN not in message
    assert _FAKE_JWT not in message
    assert "call with" in message


def test_filter_redacts_mapping_args_and_non_string_msg() -> None:
    record = _record("value %(token)s", ({"token": _FAKE_RELAY_TOKEN},))
    RedactingFilter().filter(record)
    assert _FAKE_RELAY_TOKEN not in record.getMessage()

    class Carrier:
        def __str__(self) -> str:
            return f"carrier {_FAKE_RELAY_TOKEN}"

    record = _record(Carrier(), None)
    RedactingFilter().filter(record)
    assert _FAKE_RELAY_TOKEN not in record.getMessage()


def test_filter_survives_bad_format_args() -> None:
    record = _record(f"broken %d {_FAKE_RELAY_TOKEN}", ("not-a-number",))
    assert RedactingFilter().filter(record) is True
    assert _FAKE_RELAY_TOKEN not in record.getMessage()


def test_filter_redacts_exception_text_and_stack_info() -> None:
    try:
        raise RuntimeError(f"upstream refused {_FAKE_RELAY_TOKEN}")
    except RuntimeError:
        record = logging.LogRecord(
            "relay",
            logging.ERROR,
            __file__,
            1,
            "failed",
            None,
            sys.exc_info(),
            sinfo=f"Stack: api-key: {_FAKE_KEY}",
        )
    RedactingFilter().filter(record)
    rendered = logging.Formatter().format(record)
    assert _FAKE_RELAY_TOKEN not in rendered
    assert _FAKE_KEY not in rendered
    assert "RuntimeError" in rendered
