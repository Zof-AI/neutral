"""Redaction of token- and key-shaped strings before anything reaches a log."""

from __future__ import annotations

import logging
import re
from typing import Final

REDACTED: Final = "[REDACTED]"

_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"zrt_[A-Za-z0-9_\-]+"),
    re.compile(r"(?i)\bbearer\s+[^\s,;\"']+"),
    re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
    # Covers "api-key: v", "api-key=v", JSON '"api-key": "v"' and tuple "('api-key', 'v')" forms.
    re.compile(r"(?i)\bapi[-_]key[\"']?\s*[:=,]\s*[\"']?[^\s,;\"')\]]+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
)


def redact(text: str) -> str:
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


class RedactingFilter(logging.Filter):
    """Formats the record once, then redacts, so secrets in ``msg`` or ``args`` never escape."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except (TypeError, ValueError, KeyError):
            # A bad format must not drop the line or leak raw args; keep only the template.
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            # Formatters reuse a cached exc_text, so rendering it here lets us redact it.
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True
