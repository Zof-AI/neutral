"""Picker rows for a harness whose inference binding names its models."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Final

_logger = logging.getLogger(__name__)

# The provider ids each harness's launch renders a bound provider under, so a row's id is the
# spelling that launch takes.
_PI_PROVIDER_ID: Final = "zof-neutral-openai"
_OPENCODE_PROVIDER_ID: Final = "zof-neutral"

# Pi and OpenCode render the binding into their own catalogs; Codex lists its built-in one.
_BINDING_PICKER_HARNESSES: Final = frozenset({"codex-native"})


def binding_model_rows(harness: str, models: Sequence[str]) -> list[dict[str, object]]:
    """Rows in the shape each harness's picker already reads; the first model is the default."""
    from zof_neutral.models.inference_config import normalize_inference_harness

    harness = normalize_inference_harness(harness)
    rows: list[dict[str, object]] = []
    for index, model in enumerate(models):
        if harness == "pi-native":
            qualified = f"{_PI_PROVIDER_ID}/{model}"
            row: dict[str, object] = {"id": qualified, "model": qualified, "displayName": model}
        elif harness == "opencode-native":
            qualified = f"{_OPENCODE_PROVIDER_ID}/{model}"
            row = {
                "id": qualified,
                "model": model,
                "providerID": _OPENCODE_PROVIDER_ID,
                "displayName": qualified,
                "name": model,
            }
        else:
            row = {"id": model, "model": model, "displayName": model}
        row["isDefault"] = index == 0
        rows.append(row)
    return rows


def _configured_binding_rows(harness: str) -> list[dict[str, object]] | None:
    from zof_neutral.models.inference_config import binding_models, load_runtime_inference_config

    try:
        models = binding_models(load_runtime_inference_config(), harness)
    except Exception:  # a broken binding fails at launch with its own message
        _logger.debug("binding model list unavailable for %s", harness, exc_info=True)
        return None
    return binding_model_rows(harness, models) if models else None


async def bound_model_options(harness: str) -> list[dict[str, object]] | None:
    """The binding's rows when it decides the picker: always under the relay, else for Codex.

    :returns: ``None`` when the harness's own catalog should answer.
    :raises ModelRelayLaunchRefused: When the relay is on and can't serve this harness.
    """
    from zof_neutral.models.inference_config import normalize_inference_harness
    from zof_neutral.runner.model_relay_session import relay_model_options

    rows = await relay_model_options(harness)
    if rows is not None:
        return rows
    if normalize_inference_harness(harness) not in _BINDING_PICKER_HARNESSES:
        return None
    return await asyncio.to_thread(_configured_binding_rows, harness)
