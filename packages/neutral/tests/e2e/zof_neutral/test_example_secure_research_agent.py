"""End-to-end test for ``examples/secure_research_agent.yaml``.

The example declares three tools backed by simple Python
callables (``web_search``, ``read_internal_doc``, ``run_shell``)
plus a :class:`FunctionPolicy` that gates which tools can fire
based on prompt content. No external services — runs entirely
from the venv.

**What breaks if this fails:**
- Spec parser regresses on mixed tool types (function +
  cancellable_function + a policy in the same YAML).
- The FunctionPolicy's tool-gating hook drops from the agent
  loop's tool-call phase.
- Dotted-callable resolution for agent-local Python modules
  (our per-agent duplicated ``tool_functions.py`` copy) breaks.
"""

from __future__ import annotations

from pathlib import Path

from tests.e2e.zof_neutral._example_helpers import (
    assert_completed_one_shot,
    run_one_shot,
)
from tests.e2e.zof_neutral.conftest import configure_mock_llm


def test_secure_research_agent_one_shot(
    zof_neutral_python: Path,
    zof_neutral_repo_root: Path,
    mock_credentials_env: dict[str, str],
    mock_llm_server_url: str,
) -> None:
    """
    Run the secure_research_agent one-shot. Fake tools mean no
    external network calls; the policy fires during the tool
    phase of the agent loop.

    Uses the mock LLM server for deterministic responses.

    :param zof_neutral_python: Interpreter with zof-neutral +
        openai-agents installed.
    :param zof_neutral_repo_root: Repo root for subprocess cwd.
    :param mock_credentials_env: Mock-LLM env vars.
    :param mock_llm_server_url: Mock server URL for configuring
        response queues.
    """
    configure_mock_llm(mock_llm_server_url, [{"text": "OK"}])
    result = run_one_shot(
        zof_neutral_python=zof_neutral_python,
        zof_neutral_repo_root=zof_neutral_repo_root,
        zof_neutral_credentials_env=mock_credentials_env,
        example_name="secure_research_agent",
        model="mock-model",
    )
    assert_completed_one_shot(result, "secure_research_agent")
