"""How a Claude subscription token from ``claude setup-token`` is told apart and sent upstream."""

from __future__ import annotations

from typing import Final

CLAUDE_OAUTH_TOKEN_PREFIX: Final = "sk-ant-oat"
# The Messages API takes a subscription token as a Bearer only with this beta.
CLAUDE_OAUTH_BETA: Final = "oauth-2025-04-20"


def is_claude_oauth_token(value: str) -> bool:
    return value.startswith(CLAUDE_OAUTH_TOKEN_PREFIX)


def with_oauth_beta(beta: str) -> str:
    """*beta* (an ``anthropic-beta`` value, maybe empty) with the OAuth beta added once."""
    values = [value.strip() for value in beta.split(",") if value.strip()]
    if CLAUDE_OAUTH_BETA not in values:
        values.append(CLAUDE_OAUTH_BETA)
    return ",".join(values)


__all__ = [
    "CLAUDE_OAUTH_BETA",
    "CLAUDE_OAUTH_TOKEN_PREFIX",
    "is_claude_oauth_token",
    "with_oauth_beta",
]
