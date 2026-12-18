"""Zof Neutral: A declarative agent authoring and runtime framework."""

# Some libraries we transitively depend on call ``hashlib.md5()``
# without ``usedforsecurity=False`` for non-security content hashes.
# On FIPS-enabled OpenSSL builds the bare md5 constructor raises
# ``ValueError: digital envelope routines: EVP_DigestInit_ex disabled
# for FIPS``, which crashes the entire framework boot. Patch md5 here,
# at the package import boundary, so every consumer — including
# subprocesses spawned via ``-m zof_neutral`` in e2e tests — picks up
# the fix before any dependency import touches it. The flag is the
# standard Python 3.9+ opt-out for non-security md5 calls and is a
# harmless no-op on non-FIPS hosts.
import hashlib as _fips_safe_hashlib

_fips_safe_orig_md5 = _fips_safe_hashlib.md5


def _fips_safe_md5(*args, **kwargs):  # type: ignore[no-untyped-def]
    kwargs.setdefault("usedforsecurity", False)
    return _fips_safe_orig_md5(*args, **kwargs)


_fips_safe_hashlib.md5 = _fips_safe_md5

# The public names below re-export lazily (PEP 562). This package init is on
# the hot path of every ``python -m zof_neutral.<hook>`` subprocess Claude Code
# spawns — once per streamed text chunk (the TUI blocks on the MessageDisplay
# hook), per statusline refresh, and per tool call — and eagerly importing the
# datamodel/executor graph here cost those spawns ~250 ms each. Names resolve
# on first attribute access and are cached in module globals; the import-graph
# guards live in tests/harnesses/claude_native/test_claude_native_message_display_hook.py and the
# wall-clock trend in the ``native_hook_spawn`` benchmark journey.
import importlib  # noqa: E402
from typing import TYPE_CHECKING, Any  # noqa: E402

from zof_neutral import _moved_modules  # noqa: E402

_moved_modules.install()

if TYPE_CHECKING:
    from zof_neutral.inner.claude_sdk_executor import ClaudeSDKExecutor as ClaudeSDKExecutor
    from zof_neutral.inner.codex_executor import CodexExecutor as CodexExecutor
    from zof_neutral.inner.databricks_executor import DatabricksExecutor as DatabricksExecutor
    from zof_neutral.inner.datamodel import (
        AgentDef as AgentDef,
    )
    from zof_neutral.inner.datamodel import (
        Connection as Connection,
    )
    from zof_neutral.inner.datamodel import (
        Credentials as Credentials,
    )
    from zof_neutral.inner.datamodel import (
        History as History,
    )
    from zof_neutral.inner.datamodel import (
        Memory as Memory,
    )
    from zof_neutral.inner.datamodel import (
        MemoryConfig as MemoryConfig,
    )
    from zof_neutral.inner.datamodel import (
        Message as Message,
    )
    from zof_neutral.inner.datamodel import (
        ParamDef as ParamDef,
    )
    from zof_neutral.inner.datamodel import (
        SessionState as SessionState,
    )
    from zof_neutral.inner.executor import (
        Executor as Executor,
    )
    from zof_neutral.inner.executor import (
        ExecutorConfig as ExecutorConfig,
    )
    from zof_neutral.inner.executor import (
        ExecutorError as ExecutorError,
    )
    from zof_neutral.inner.executor import (
        ExecutorEvent as ExecutorEvent,
    )
    from zof_neutral.inner.executor import (
        TextChunk as TextChunk,
    )
    from zof_neutral.inner.executor import (
        ToolCallComplete as ToolCallComplete,
    )
    from zof_neutral.inner.executor import (
        ToolCallRequest as ToolCallRequest,
    )
    from zof_neutral.inner.executor import (
        TurnCancelled as TurnCancelled,
    )
    from zof_neutral.inner.executor import (
        TurnComplete as TurnComplete,
    )
    from zof_neutral.inner.loader import load_agent_def as load_agent_def
    from zof_neutral.inner.open_responses_sdk import OpenResponsesExecutor as OpenResponsesExecutor
    from zof_neutral.inner.openai_agents_sdk_executor import (
        OpenAIAgentsSDKExecutor as OpenAIAgentsSDKExecutor,
    )
    from zof_neutral.inner.policies import (
        FunctionPolicy as FunctionPolicy,
    )
    from zof_neutral.inner.policies import (
        Policy as Policy,
    )
    from zof_neutral.inner.policies import (
        PolicyAction as PolicyAction,
    )
    from zof_neutral.inner.policies import (
        PolicyResult as PolicyResult,
    )
    from zof_neutral.inner.policies import (
        PromptPolicy as PromptPolicy,
    )
    from zof_neutral.inner.tools import (
        AgentTool as AgentTool,
    )
    from zof_neutral.inner.tools import (
        CancellableFunctionTool as CancellableFunctionTool,
    )
    from zof_neutral.inner.tools import (
        FunctionTool as FunctionTool,
    )
    from zof_neutral.inner.tools import (
        HandoffTool as HandoffTool,
    )
    from zof_neutral.inner.tools import (
        InheritedTool as InheritedTool,
    )
    from zof_neutral.inner.tools import (
        MCPTool as MCPTool,
    )
    from zof_neutral.inner.tools import (
        SkillTool as SkillTool,
    )
    from zof_neutral.inner.tools import (
        Tool as Tool,
    )
    from zof_neutral.inner.tracing import (
        disable_tracing as disable_tracing,
    )
    from zof_neutral.inner.tracing import (
        enable_tracing as enable_tracing,
    )
    from zof_neutral.inner.tracing import (
        is_tracing_enabled as is_tracing_enabled,
    )

# Public name → defining module for the always-present re-exports.
_LAZY_EXPORTS = {
    "AgentDef": "zof_neutral.inner.datamodel",
    "Connection": "zof_neutral.inner.datamodel",
    "Credentials": "zof_neutral.inner.datamodel",
    "History": "zof_neutral.inner.datamodel",
    "Memory": "zof_neutral.inner.datamodel",
    "MemoryConfig": "zof_neutral.inner.datamodel",
    "Message": "zof_neutral.inner.datamodel",
    "ParamDef": "zof_neutral.inner.datamodel",
    "SessionState": "zof_neutral.inner.datamodel",
    "Executor": "zof_neutral.inner.executor",
    "ExecutorConfig": "zof_neutral.inner.executor",
    "ExecutorError": "zof_neutral.inner.executor",
    "ExecutorEvent": "zof_neutral.inner.executor",
    "TextChunk": "zof_neutral.inner.executor",
    "ToolCallComplete": "zof_neutral.inner.executor",
    "ToolCallRequest": "zof_neutral.inner.executor",
    "TurnCancelled": "zof_neutral.inner.executor",
    "TurnComplete": "zof_neutral.inner.executor",
    "FunctionPolicy": "zof_neutral.inner.policies",
    "Policy": "zof_neutral.inner.policies",
    "PolicyAction": "zof_neutral.inner.policies",
    "PolicyResult": "zof_neutral.inner.policies",
    "PromptPolicy": "zof_neutral.inner.policies",
    "AgentTool": "zof_neutral.inner.tools",
    "CancellableFunctionTool": "zof_neutral.inner.tools",
    "FunctionTool": "zof_neutral.inner.tools",
    "HandoffTool": "zof_neutral.inner.tools",
    "InheritedTool": "zof_neutral.inner.tools",
    "MCPTool": "zof_neutral.inner.tools",
    "SkillTool": "zof_neutral.inner.tools",
    "Tool": "zof_neutral.inner.tools",
    "load_agent_def": "zof_neutral.inner.loader",
    "disable_tracing": "zof_neutral.inner.tracing",
    "enable_tracing": "zof_neutral.inner.tracing",
    "is_tracing_enabled": "zof_neutral.inner.tracing",
}

# Optional executors resolve to ``None`` when their extra's dependencies are
# absent, matching the former eager try/except imports. Databricks also
# tolerates ``OSError``: its SDK can raise one probing credentials at import.
_OPTIONAL_EXPORTS = {
    "DatabricksExecutor": ("zof_neutral.inner.databricks_executor", (OSError, ImportError)),
    "ClaudeSDKExecutor": ("zof_neutral.inner.claude_sdk_executor", (ImportError,)),
    "OpenResponsesExecutor": ("zof_neutral.inner.open_responses_sdk", (ImportError,)),
    "OpenAIAgentsSDKExecutor": ("zof_neutral.inner.openai_agents_sdk_executor", (ImportError,)),
    "CodexExecutor": ("zof_neutral.inner.codex_executor", (ImportError,)),
}


def __getattr__(name: str) -> Any:
    """Resolve a lazy re-export (or submodule) on first attribute access."""
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        value = getattr(importlib.import_module(target), name)
        globals()[name] = value
        return value
    optional = _OPTIONAL_EXPORTS.get(name)
    if optional is not None:
        target, absent_exceptions = optional
        try:
            value = getattr(importlib.import_module(target), name)
        except absent_exceptions:
            value = None
        globals()[name] = value
        return value
    # The eager imports used to bind ``inner`` (and other submodules touched
    # by them) as package attributes; keep ``zof_neutral.<submodule>`` access
    # working for consumers that only ran ``import zof_neutral``.
    try:
        return importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as exc:
        if exc.name != f"{__name__}.{name}":
            raise
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


def __dir__() -> list[str]:
    """Include the lazy re-exports in ``dir(zof-neutral)``."""
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "AgentDef",
    "AgentTool",
    "CancellableFunctionTool",
    "ClaudeSDKExecutor",
    "CodexExecutor",
    "Connection",
    "Credentials",
    "DatabricksExecutor",
    "Executor",
    "ExecutorConfig",
    "ExecutorError",
    "ExecutorEvent",
    "FunctionPolicy",
    "FunctionTool",
    "HandoffTool",
    "History",
    "InheritedTool",
    "MCPTool",
    "Memory",
    "MemoryConfig",
    "Message",
    "OpenAIAgentsSDKExecutor",
    "OpenResponsesExecutor",
    "ParamDef",
    "Policy",
    "PolicyAction",
    "PolicyResult",
    "PromptPolicy",
    "SessionState",
    "SkillTool",
    "TextChunk",
    "Tool",
    "ToolCallComplete",
    "ToolCallRequest",
    "TurnCancelled",
    "TurnComplete",
    "disable_tracing",
    "enable_tracing",
    "is_tracing_enabled",
    "load_agent_def",
]
