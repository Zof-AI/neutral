"""Serve a human's addressed advisory turn in their current coding room."""

import asyncio
import hashlib
import re
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import cast
from uuid import uuid4

from fastapi import Request

from zof_neutral.db.account_authority import account_generation
from zof_neutral.db.workspace_cache import WorkspaceScopedCache
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.harness_aliases import canonicalize_harness
from zof_neutral.inner._subprocess_lifecycle import to_thread_joined
from zof_neutral.native.native_coding_agents import NATIVE_CODING_AGENTS
from zof_neutral.runtime import pending_inputs
from zof_neutral.server import zof_repository_binding
from zof_neutral.server.auth import LEVEL_EDIT, AuthProvider
from zof_neutral.server.neutral_room_requests import approved_step
from zof_neutral.server.neutral_rooms import WITHOUT_FILES_KEY, typed_message
from zof_neutral.server.permissions import check_session_access
from zof_neutral.server.routes._sessions.helpers import (
    _build_actor,
    _build_new_item,
    _evaluate_output_policy,
    _publish_external_assistant_message,
    _publish_external_conversation_item,
    _publish_input_consumed,
    _stable_id_reuse_is_exact_retry,
    _web_send_stable_id,
)
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.server.startup_inputs import StartupInputContext
from zof_neutral.server.zof_verification import verification_configured
from zof_neutral.server.zof_workspace_answers import (
    ADDRESS,
    GENERIC_NOTICE,
    MENTION,
    NO_ACCESS,
    reference_is_current,
    without_address,
    workspace_reference_item,
    workspace_turn,
)
from zof_neutral.session_level_cap import ZOF_SPEAKER_CLAIM
from zof_neutral.stores.agent_store import AgentStore
from zof_neutral.stores.conversation_store import PENDING_INPUT_RESPONSE_ID, ConversationStore
from zof_neutral.stores.entities import Conversation
from zof_neutral.stores.entities.conversation import MessageData
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.zof import DIRECT_RESPONSE_PREFIX, ROOM_REQUEST_RESPONSE_PREFIX
from zof_neutral.zof.copilot_client import (
    ADVISORY_NOTICE,
    ZofCopilotError,
    chat_sync,
    load_settings,
)
from zof_neutral.zof.history import message_with_history

# Locally concurrent sends queue in order. The durable claim fences other replicas.
_room_locks: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache(
    weakref.WeakValueDictionary
)


@asynccontextmanager
async def _room_turn(store: ConversationStore, room: str) -> AsyncIterator[None]:
    lock = _room_locks.setdefault(room, asyncio.Lock())
    async with lock:
        labels = await asyncio.to_thread(store.get_labels, room, (ZOF_SPEAKER_CLAIM,))
        previous = labels.get(ZOF_SPEAKER_CLAIM)
        now = int(time.time())
        expiry = previous.partition(":")[0] if previous else ""
        if expiry.isascii() and expiry.isdigit() and len(expiry) <= 12 and int(expiry) > now:
            raise ZofNeutralError(
                "A Zof reply is in progress in this room", code=ErrorCode.CONFLICT
            )
        claim = f"{now + 300}:{uuid4().hex}"
        try:
            if not await to_thread_joined(
                store.replace_label_if, room, ZOF_SPEAKER_CLAIM, expected=previous, value=claim
            ):
                raise ZofNeutralError(
                    "A Zof reply is in progress in this room", code=ErrorCode.CONFLICT
                )
            # Leave time for the database write and cleanup before another replica
            # can recover a crashed request. A personal Console turn can take 120s.
            async with asyncio.timeout(240):
                yield
        except TimeoutError as exc:
            raise ZofNeutralError(
                "Zof could not finish this reply in time. Send the message again.",
                code=ErrorCode.CONFLICT,
            ) from exc
        finally:
            await to_thread_joined(
                store.replace_label_if, room, ZOF_SPEAKER_CLAIM, expected=claim, value=None
            )


# A leading "@Claude", "@Claude Code" or "@claude-code" names a native agent.
_AGENT_ADDRESS = re.compile(r"^\s*@([a-z][a-z0-9]*?)(?:[ -]?code)?(?=[\s,:!?.]|$)", re.I)


def _tagged_agent(text: str) -> tuple[str, str] | None:
    """Return the display name and harness of the native agent *text* starts by tagging."""
    match = _AGENT_ADDRESS.match(text)
    if not match or ADDRESS.match(text):
        return None
    tag = match.group(1).casefold()
    for agent in NATIVE_CODING_AGENTS:
        names = (agent.key, agent.terminal_name, agent.display_name.split()[0])
        if tag in {name.casefold() for name in names}:
            return agent.display_name, agent.harness
    return None


def addressed_absent_agent(text: str, harness: str | None) -> str | None:
    """Name the native agent a message tags when that agent is not this room's agent.

    A room runs one agent and the upstream project has no per-message agent routing,
    so the room's agent would otherwise answer in the tagged agent's place.
    """
    agent = _tagged_agent(text)
    if (
        not harness
        or agent is None
        or canonicalize_harness(harness) == canonicalize_harness(agent[1])
    ):
        return None
    return agent[0]


def absent_agent_notice(name: str) -> str:
    return (
        f"{name} isn't in this room, so no agent received this message. "
        f"To ask {name}, add it to this room from the agent list next to the title."
    )


# Recorded verification starts only from a posted commit link. Advice must not
# stand in for a verdict on a revision someone typed, as in "@Zof, verify this 1a2b3c4".
_TYPED_CHECK = re.compile(
    r"^(?:please\s+)?(?:verify|check|test|re-?test)\b.*?\b((?=[0-9a-f]*\d)[0-9a-f]{7,40})\b",
    re.I | re.S,
)


def typed_check_notice(question: str, repo: str | None = None) -> str | None:
    """The fixed reply to a typed check request. *repo* is the session's workspace repository."""
    match = _TYPED_CHECK.match(without_address(question))
    if not match:
        return None
    if not verification_configured():
        return (
            f"Commit verification isn't set up on this Neutral server, so Zof can't verify "
            f"{match.group(1)[:12]}. Ask your Neutral administrator to turn it on."
        )
    if repo is None:
        # Never guess which repository a bare ID belongs to: ask.
        return (
            f"Which repository is {match.group(1)[:12]} in? Zof verifies a posted commit, "
            "not a typed ID. Post its full commit link, like "
            "https://github.com/owner/name/commit/<full ID>, choose Reply on that message "
            "and send @Zof, check this."
        )
    return (
        "Zof verifies a posted commit, not a typed ID. Post the full commit link from "
        f"github.com/{repo}, choose Reply on that message and send @Zof, check this."
    )


async def _room_typed_check_notice(
    question: str, conv: Conversation, store: ConversationStore
) -> str | None:
    notice = typed_check_notice(question)
    if notice is None or not verification_configured():
        return notice
    room = await asyncio.to_thread(zof_repository_binding.room_of, conv, store.get_conversation)
    repo = zof_repository_binding.session_repository(room.labels) if room is not None else None
    return typed_check_notice(question, repo)


def addresses_zof(text: str) -> bool:
    """Whether *text* is a question for Zof's own reply.

    "hi @zof" asks Zof as plainly as "@zof hi". A message that starts by tagging
    another agent, as in "@codex ask @zof", stays with that agent.
    """
    if not ADDRESS.match(text) and (_tagged_agent(text) or not MENTION.search(text)):
        return False
    question = without_address(text)
    # Posted checks and workspace-diff requests have separate evidence and host paths.
    command = " ".join(question.partition("\n")[0].casefold().rstrip(".!?").split())
    return bool(command) and command not in {"check this", "review this", "review this diff"}


def zof_answers_here(harness: str | None) -> bool:
    """Whether Zof can take a turn in a session whose agent runs *harness*."""
    return bool(harness) and load_settings() is not None


def direct_question(event: SessionEventInput, harness: str | None) -> str | None:
    if not harness or harness == "zof":
        return None
    if event.type != "message" or event.data.get("role") != "user" or event.data.get("is_meta"):
        return None
    typed = typed_message(event.data.get("content"))
    if typed is None:
        return None
    text = typed[0]
    if addressed_absent_agent(text, harness):
        return text
    return text if addresses_zof(text) else None


def _room_transcript(store: ConversationStore, room: str, source: str) -> list[dict[str, str]]:
    rows = store.list_items(room, order="desc", type="message", limit=20).data
    messages = []
    for item in reversed(rows):
        data = item.data
        if (
            item.id == source
            or item.response_id == PENDING_INPUT_RESPONSE_ID
            or not isinstance(data, MessageData)
            or data.is_meta
        ):
            continue
        if item.response_id.startswith(ROOM_REQUEST_RESPONSE_PREFIX):
            # Only what was approved counts as said to anyone; the rest Zof never sees.
            asked = approved_step(store, room, item.id)
            if asked is not None:
                messages.append({"role": data.role, "text": str(asked["text"])})
            continue
        # Serialize through the same projection as GET /items; a saved verification
        # may contain receipt details the room renders only as a link.
        content = item.to_api_dict().get("content", [])
        # Zof's file-free sentences: the reply goes to the whole room, viewers included.
        text = "\n".join(
            hidden if isinstance(hidden := block.get(WITHOUT_FILES_KEY), str) else block["text"]
            for block in content
            if block.get("type") in {"text", "input_text", "output_text"}
            and isinstance(block.get("text"), str)
        )
        if text and "/zof/workspace-answers/" not in text:
            messages.append({"role": data.role, "text": text})
    return messages


async def zof_advice(
    store: ConversationStore,
    room: str,
    actor: str,
    question: str,
    source: str,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> str:
    """Zof's advisory answer to *question* with the room's recent history, or why not."""
    try:
        settings = load_settings()
        if settings is None:
            raise ZofCopilotError("not_configured")
        transcript = await asyncio.to_thread(_room_transcript, store, room, source)
        if recheck is not None:
            await recheck()
        result = await chat_sync(
            settings,
            conversation_id=f"neutral:{room}",
            actor_id=actor,
            message=message_with_history(question, transcript),
            context={"source": "zof-neutral", "via": "direct_mention"},
        )
        if not result.strip():
            raise ZofCopilotError("unavailable")
        return f"{result}\n\n{GENERIC_NOTICE}\n\n{ADVISORY_NOTICE}"
    except ZofCopilotError as exc:
        return exc.user_message


async def answer_as_zof(
    request: Request | StartupInputContext,
    event: SessionEventInput,
    question: str,
    actor: str,
    conv: Conversation,
    store: ConversationStore,
    permissions: PermissionStore | None,
    auth: AuthProvider | None,
    agents: AgentStore | None,
) -> dict[str, bool | str]:
    room = conv.id
    source = _web_send_stable_id(event) or uuid4().hex
    response = DIRECT_RESPONSE_PREFIX + source
    user = _build_new_item(event, response, created_by=actor).model_copy(
        update={"stable_id": source}
    )
    ack: dict[str, bool | str] = {"queued": False, "item_id": source, "answered_by": "zof"}
    generation = account_generation(actor)

    def allowed() -> bool:
        current = store.get_conversation(room, label_keys=())
        account = permissions.get_user(actor) if permissions else None
        return bool(
            permissions
            and account
            and account.account_generation == generation
            and current
            and not current.archived
            and check_session_access(
                actor, room, LEVEL_EDIT, permissions, store, conversation=current
            )
        )

    async def recheck() -> None:
        if not await asyncio.to_thread(allowed):
            raise ZofNeutralError(
                "This Zof turn is no longer authorized", code=ErrorCode.FORBIDDEN
            )

    async with _room_turn(store, room):
        await recheck()
        previous = await asyncio.to_thread(store.get_item, room, source)
        deferred = isinstance(request, StartupInputContext)
        if previous is not None and not (
            deferred and previous.response_id == PENDING_INPUT_RESPONSE_ID
        ):
            if previous.response_id == response and _stable_id_reuse_is_exact_retry(
                previous, user
            ):
                return ack
            raise ZofNeutralError(
                "This message ID already belongs to a different turn", code=ErrorCode.CONFLICT
            )

        # Workspace lookup consumes only the server-verified actor and returns a
        # sender-bound reference. Raw personal answers never enter the shared transcript.
        # direct_question admits a non-Zof tag only for an agent absent from this room.
        absent = _tagged_agent(question)
        fixed = (
            absent_agent_notice(absent[0])
            if absent
            else await _room_typed_check_notice(question, conv, store)
        )
        workspace = (
            None
            if fixed
            else await workspace_turn(
                cast(Request, request), auth, room, actor, source, question, recheck
            )
        )
        if fixed:
            answer = fixed
        elif workspace is None:
            answer = await zof_advice(store, room, actor, question, source, recheck)
        else:
            answer = workspace.text + ("\n\n" + ADVISORY_NOTICE if workspace.advisory else "")

        ref = workspace.ref if workspace else None
        if ref and not await reference_is_current(cast(Request, request), auth, room, actor, ref):
            ref, answer = None, NO_ACCESS
        output = SessionEventInput(
            type="message",
            data={
                "role": "assistant",
                "agent": "zof",
                "content": [{"type": "output_text", "text": answer}],
            },
        )
        if agents is not None and conv.agent_id is not None:
            verdict = await _evaluate_output_policy(
                room, conv, output, store, agents, None, actor=_build_actor(actor), turn_final=True
            )
            if verdict is not None:
                output, ref = verdict["_denied_body"], None
        reply = _build_new_item(output, response).model_copy(
            update={"stable_id": hashlib.sha256(f"{room}:{response}".encode()).hexdigest()[:32]}
        )
        await recheck()
        if isinstance(request, StartupInputContext):
            if not await request.claim(store, room):
                return {"queued": True}
            user = user.model_copy(update={"replaces_pending_id": request.input_id})

        # Save both messages together; a server restart cannot leave a human
        # question in the native harness's history without its matching answer.
        items = [user, reply]
        if ref is not None:
            items.append(workspace_reference_item(room, source, ref))
        run_items = list(workspace.items) if workspace is not None else []
        stored = await asyncio.to_thread(store.append, room, [*items, *run_items])
        if not stored[0].deduplicated:
            _publish_input_consumed(
                room,
                stored[0],
                cleared_pending_id=(
                    pending_inputs.make_pending_id(room, source) if deferred else source
                ),
            )
        if not stored[1].deduplicated:
            _publish_external_assistant_message(
                room, stored[1], response_id=response, agent_name="zof"
            )
        for extra in stored[2:]:
            if not extra.deduplicated:
                _publish_external_conversation_item(room, extra)
        return ack
