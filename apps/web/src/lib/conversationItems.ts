// TypeScript types mirroring the server's `ConversationItem` discriminated
// union, plus fetch helpers for cursor-paginated history loading.
//
// The server flattens the union — each item carries its type-
// specific fields directly alongside the common ones (`id`, `type`,
// `response_id`, `status`), with no nested `{type, data}` wrapper.
//
// Source of truth for the shape: `zof_neutral/stores/entities/conversation.py`
// + `zof_neutral/server/routes/conversations.py:54-67` (`to_api_dict`).
//
// We model only the fields the renderer needs. Unknown future types are
// passed through silently as `BaseItem & Record<string, unknown>` so the
// translator can skip them without crashing.

import type { MessageContentBlock } from "./blocks";
import type { RoomLandEndedEvent } from "./events";

export interface BaseItem {
  id: string;
  type: string;
  response_id: string;
  status: string;
  /** Server-side creation time (unix epoch seconds). Drives the
   *  completed-turn "Worked for" duration for reloaded history. */
  created_at?: number;
}

/** Only the opaque reference is suitable for the shared transcript. */
export function workspaceAnswerReference(item: Record<string, unknown>): string | null {
  if (
    item.type !== "resource_event" ||
    item.event_type !== "session.resource.created" ||
    item.resource_type !== "zof_workspace_answer" ||
    typeof item.resource_id !== "string" ||
    !item.resource_id ||
    typeof item.id !== "string" ||
    !item.id ||
    typeof item.response_id !== "string" ||
    !item.response_id
  )
    return null;
  const resource = item.resource;
  if (resource === null || typeof resource !== "object" || !("ref" in resource)) return null;
  return typeof resource.ref === "string" && /^[A-Za-z0-9_-]{40,1024}$/.test(resource.ref)
    ? resource.ref
    : null;
}

export interface MessageItem extends BaseItem {
  type: "message";
  role: "user" | "assistant";
  content: MessageContentBlock[];
  /** Agent name; assistant-only. Server alias for `agent`. */
  model?: string;
  /** Human author email; omitted for agent/tool/system items. */
  created_by?: string;
  /** Explicit user action, possibly server-expanded skill instructions.
   * Independent of is_meta; client-settable by convention, not a trust signal. */
  user_authored?: boolean;
  /** Message source, e.g. `"loop"`; used for display and pending-input reconciliation. */
  origin?: string;
  /** Hidden durable context such as injected skill instructions. */
  is_meta?: boolean;
  /** Assistant-only marker for durable partial text from an interrupted turn. */
  interrupted?: boolean;
  /** Native live-preview stream finalized by this persisted assistant message. */
  stream_message_id?: string;
  /** Assistant-only harness label as stored, e.g. Codex `commentary`; may be newer than this client. */
  phase?: string;
  /** The room agent that wrote a reply mirrored into its room; see `roomReplyAgent`. */
  room_agent?: unknown;
}

/** Turn id of a message routed to, or answered by, one agent in a shared room. */
export const ROOM_AGENT_TURN = /^room_(?:agent|request)_[0-9a-f]{32}$/;

/** Speaker names shown on individual assistant replies. */
export type ReplySpeaker = "Claude Code" | "Claude Agent SDK" | "Codex" | "Zof";

export function replySpeaker(item: {
  role?: unknown;
  model?: unknown;
  response_id?: unknown;
}): ReplySpeaker | undefined {
  if (item.role !== "assistant") return undefined;
  if (item.model === "codex-native-ui") return "Codex";
  if (typeof item.response_id !== "string") return undefined;
  // Match the registered agent and its turn format. Model slugs and room
  // defaults can also appear in imported or proxied conversations.
  // A room member agent's reply is mirrored into the room under a room turn id.
  if (
    item.model === "claude-native-ui" &&
    (/^resp_claude_[0-9a-f]{32}$/.test(item.response_id) || ROOM_AGENT_TURN.test(item.response_id))
  )
    return "Claude Code";
  if (item.model === "claude-advisory" && /^resp_[0-9a-f]{24}$/.test(item.response_id))
    return "Claude Agent SDK";
  if (item.model === "zof" && /^zof_speaker_[0-9a-f]{32}$/.test(item.response_id)) return "Zof";
  return undefined;
}

/** Which of a room's agents wrote a reply, told apart from others of its kind. */
export interface RoomReplyAgent {
  key: string;
  name: string;
  /** Its turn ended in an error, which the reply explains. */
  failed: boolean;
}

/** A room reply's agent; only the server issues room turn ids, so other messages name none. */
export function roomReplyAgent(item: {
  room_agent?: unknown;
  response_id?: unknown;
}): RoomReplyAgent | undefined {
  if (typeof item.response_id !== "string" || !ROOM_AGENT_TURN.test(item.response_id)) return;
  if (item.room_agent === null || typeof item.room_agent !== "object") return;
  const { key, name, failed } = item.room_agent as Record<string, unknown>;
  if (typeof key !== "string" || !key || typeof name !== "string" || !name) return;
  return { key, name, failed: failed === true };
}

/** Codex `MessagePhase`: progress narration vs. (partial or final) answer text. */
export type AssistantMessagePhase = "commentary" | "partial_answer" | "final_answer";

/** Narrow an untrusted wire value to a known phase. */
export function assistantMessagePhase(value: unknown): AssistantMessagePhase | undefined {
  return value === "commentary" || value === "partial_answer" || value === "final_answer"
    ? value
    : undefined;
}

export interface FunctionCallItem extends BaseItem {
  type: "function_call";
  name: string;
  /** JSON string per OpenAI's Responses API spec; parse before use. */
  arguments: string;
  call_id: string;
  model?: string;
}

export interface FunctionCallOutputItem extends BaseItem {
  type: "function_call_output";
  call_id: string;
  output: string;
}

/**
 * Persisted error banner. Mirrors `response.error` so historical
 * hydration can render the same destructive banner as the live stream.
 */
export interface ErrorItem extends BaseItem {
  type: "error";
  source: string;
  code: string;
  message: string;
  /** `"info"` renders as a neutral notice pill instead of a destructive error. */
  level?: "error" | "info";
  /** Friendly headline for a classified failure. Present when the runner classified it. */
  title?: string;
  /** One/two-sentence explanation of why it failed. Paired with `title`. */
  cause?: string;
  /** Concrete next step to fix it, e.g. a command to run. */
  remediation?: string;
}

export interface ReasoningItem extends BaseItem {
  type: "reasoning";
  model: string;
  summary: { type: string; text: string }[];
  content?: { type: string; text: string }[];
}

/** The provider-native tool item types the runtime persists today. */
export const NATIVE_TOOL_ITEM_TYPES = new Set<string>([
  "web_search_call",
  "file_search_call",
  "code_interpreter_call",
  "computer_call",
  "image_generation_call",
  "mcp_call",
  "mcp_list_tools",
]);

/**
 * Native tool items carry provider-specific fields directly on the item
 * (no nested `data` slot — the whole item IS the data). The translator
 * forwards the whole record into `NativeToolBlock.data`.
 */
export type NativeToolItem = BaseItem & {
  type:
    | "web_search_call"
    | "file_search_call"
    | "code_interpreter_call"
    | "computer_call"
    | "image_generation_call"
    | "mcp_call"
    | "mcp_list_tools";
} & Record<string, unknown>;

export interface CompactionItem extends BaseItem {
  type: "compaction";
  summary?: string;
  last_item_id?: string;
  model?: string;
  token_count?: number;
}

/**
 * A Claude Code slash-command invocation from the embedded TUI's
 * JSONL transcript. Lives in NON_CONTENT_ITEM_TYPES server-side so
 * downstream LLMs don't see a phantom tool call.
 */
export interface SlashCommandItem extends BaseItem {
  type: "slash_command";
  /**
   * `"skill"` for plugin/Skill invocations, `"command"` for surfaced
   * CLI built-ins. Absent on items persisted before the field was
   * added — translator coerces missing/unknown values to `"skill"`.
   */
  kind?: "skill" | "command";
  /** Command name with leading `/` stripped, e.g. `dev-productivity:simplify`. */
  name: string;
  /** Raw `<command-args>` text; empty when invoked with no args. */
  arguments: string;
  /** `<local-command-stdout>` text; absent when no stdout (server strips via exclude_none). */
  output?: string;
  /** Harness/agent name — server alias for the `agent` field. */
  model?: string;
}

export interface TerminalCommandSubmission {
  pendingId?: string;
  stableId?: string;
}

/** Missing means legacy; an empty object explicitly consumed no web submission. */
export function terminalCommandSubmission(value: unknown): TerminalCommandSubmission | undefined {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return undefined;
  const record = value as Record<string, unknown>;
  return {
    ...(typeof record.pending_id === "string" ? { pendingId: record.pending_id } : {}),
    ...(typeof record.stable_id === "string" ? { stableId: record.stable_id } : {}),
  };
}

/**
 * A runner-side terminal command (`!cmd`) observed in a Claude Code
 * embedded TUI transcript. Two items per invocation: one `kind="input"`
 * (the command text) and one `kind="output"` (stdout + stderr).
 */
export interface TerminalCommandItem extends BaseItem {
  type: "terminal_command";
  submission?: { pending_id?: string; stable_id?: string };
  /** `"input"` for the command text; `"output"` for stdout/stderr. */
  kind: "input" | "output";
  /** The raw command string; present when `kind="input"`. */
  input?: string;
  /** Captured stdout; present when `kind="output"`. */
  stdout?: string;
  /** Captured stderr; present when `kind="output"`. */
  stderr?: string;
}

/**
 * An intelligent-model-router decision item. Display-only (server-side
 * NON_CONTENT_ITEM_TYPES), so the model never sees it; the web UI renders
 * it as a muted chip at its transcript position.
 */
export interface RoutingDecisionItem extends BaseItem {
  type: "routing_decision";
  /** Model id the router chose, e.g. `databricks-claude-opus-4-8`. */
  model: string;
  /** `true` when the brain ran on `model`; `false` = "would have picked". */
  applied: boolean;
  /** The router's one-line rationale. */
  rationale: string;
  /** Sub-agent name when mirrored into the parent session; undefined otherwise. */
  agent?: string;
}

export type ConversationItem =
  | MessageItem
  | FunctionCallItem
  | FunctionCallOutputItem
  | ErrorItem
  | ReasoningItem
  | NativeToolItem
  | CompactionItem
  | SlashCommandItem
  | RoutingDecisionItem
  | TerminalCommandItem
  | (BaseItem & Record<string, unknown>);

/** Fields of a Land run's end, shared by the `room.land_ended` event and its stored item. */
export function parseRoomLandEnd(
  fields: Record<string, unknown>,
): Omit<RoomLandEndedEvent, "type" | "conversationId"> | null {
  const { land_id: landId, outcome, sentence, commit, started_at: startedAt } = fields;
  if (typeof landId !== "string" || !landId) return null;
  if (outcome !== "landed" && outcome !== "refused") return null;
  if (typeof sentence !== "string" || !sentence) return null;
  if (typeof startedAt !== "string" || !startedAt) return null;
  return {
    landId,
    outcome,
    sentence,
    commit: typeof commit === "string" && commit ? commit : null,
    startedAt,
    checked: typeof fields.checked === "boolean" ? fields.checked : null,
  };
}

/** What a room's agent is doing, shared by the member list and its live event. */
export interface RoomAgentActivity {
  /** What its running turn is doing, e.g. "editing web/pay.ts"; null when unknown or idle. */
  activity: string | null;
  /** When its turn began, Unix seconds; null when no turn runs. */
  startedAt: number | null;
  /** Messages waiting for it. */
  waiting: number;
}

export function parseRoomAgentActivity(raw: Record<string, unknown>): RoomAgentActivity {
  const whole = (value: unknown) =>
    typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
  return {
    activity: typeof raw.activity === "string" && raw.activity ? raw.activity : null,
    startedAt: whole(raw.started_at),
    waiting: whole(raw.waiting) ?? 0,
  };
}

/** A stored `neutral.room.land_ended` item, from the live stream or fetched room items. */
export function roomLandEndedItem(
  item: Record<string, unknown>,
): Omit<RoomLandEndedEvent, "type" | "conversationId"> | null {
  if (
    item.type !== "resource_event" ||
    item.event_type !== "neutral.room.land_ended" ||
    item.resource_type !== "room_land_ended"
  )
    return null;
  const resource = item.resource;
  if (resource === null || typeof resource !== "object" || Array.isArray(resource)) return null;
  return parseRoomLandEnd(resource as Record<string, unknown>);
}

/** A marker points to a room-scoped check. Its claimed ledger and verdict are never display data. */
export function zofCheckMarker(
  item: Record<string, unknown>,
): { sourceItemId: string; resultItemId?: string } | null {
  if (
    item.type !== "resource_event" ||
    item.event_type !== "zof.verification" ||
    item.resource_type !== "zof_check" ||
    typeof item.resource_id !== "string" ||
    !item.resource_id
  )
    return null;
  const resource = item.resource;
  const status =
    resource && typeof resource === "object" && "status" in resource ? resource.status : undefined;
  const terminal =
    resource && typeof resource === "object" && "terminal" in resource
      ? resource.terminal === true
      : status === "passed" || status === "failed" || status === "inconclusive";
  return {
    sourceItemId: item.resource_id,
    ...(terminal && typeof item.id === "string" && item.id ? { resultItemId: item.id } : {}),
  };
}

export interface RoomAgentFileChange {
  path: string;
  change: "added" | "modified" | "deleted";
  added: number;
  removed: number;
  /** The file's unified diff hunks, cut short when `truncated`. */
  patch: string;
  truncated: boolean;
}

/** The files a room member agent changed for one reply. */
export interface RoomAgentChanges {
  agentName: string | null;
  files: RoomAgentFileChange[];
  /** Only counts, when the server keeps names and diffs from someone who may not open the files. */
  withheld?: { fileCount: number; added: number; removed: number } | null;
}

const lineCount = (value: unknown) =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : 0;

export function roomAgentChanges(item: Record<string, unknown>): RoomAgentChanges | null {
  if (
    item.type !== "resource_event" ||
    item.event_type !== "neutral.room_agent.changes" ||
    item.resource_type !== "room_agent_changes" ||
    typeof item.id !== "string" ||
    !item.id ||
    typeof item.response_id !== "string" ||
    !item.response_id
  )
    return null;
  const resource = item.resource;
  if (resource === null || typeof resource !== "object" || !("files" in resource)) return null;
  if (!Array.isArray(resource.files)) return null;
  const files = resource.files.flatMap((raw: unknown): RoomAgentFileChange[] => {
    if (raw === null || typeof raw !== "object") return [];
    const file = raw as Record<string, unknown>;
    if (typeof file.path !== "string" || !file.path) return [];
    return [
      {
        path: file.path,
        change: file.status === "added" || file.status === "deleted" ? file.status : "modified",
        added: lineCount(file.added),
        removed: lineCount(file.removed),
        patch: typeof file.patch === "string" ? file.patch : "",
        truncated: file.truncated === true,
      },
    ];
  });
  const agentName =
    "agent_name" in resource && typeof resource.agent_name === "string" && resource.agent_name
      ? resource.agent_name
      : null;
  if ("contents_withheld" in resource && resource.contents_withheld === true) {
    const counts = resource as Record<string, unknown>;
    const fileCount = lineCount(counts.file_count);
    if (fileCount === 0) return null;
    const withheld = {
      fileCount,
      added: lineCount(counts.added),
      removed: lineCount(counts.removed),
    };
    return { agentName, files: [], withheld };
  }
  if (files.length === 0) return null;
  return { agentName, files };
}

export function isMessageItem(item: ConversationItem): item is MessageItem {
  return item.type === "message";
}

export function isFunctionCallItem(item: ConversationItem): item is FunctionCallItem {
  return item.type === "function_call";
}

export function isFunctionCallOutputItem(item: ConversationItem): item is FunctionCallOutputItem {
  return item.type === "function_call_output";
}

export function isErrorItem(item: ConversationItem): item is ErrorItem {
  return item.type === "error";
}

export function isReasoningItem(item: ConversationItem): item is ReasoningItem {
  return item.type === "reasoning";
}

export function isNativeToolItem(item: ConversationItem): item is NativeToolItem {
  return NATIVE_TOOL_ITEM_TYPES.has(item.type);
}

export function isCompactionItem(item: ConversationItem): item is CompactionItem {
  return item.type === "compaction";
}

export function isSlashCommandItem(item: ConversationItem): item is SlashCommandItem {
  return item.type === "slash_command";
}

export function isRoutingDecisionItem(item: ConversationItem): item is RoutingDecisionItem {
  return item.type === "routing_decision";
}

export function isTerminalCommandItem(item: ConversationItem): item is TerminalCommandItem {
  return item.type === "terminal_command";
}

// Cursor-paginated history fetching lives in `sessionsApi.ts`
// (`fetchSessionItemsPage`) so it shares the authenticated fetch
// wrapper and the windowed-load contract with the initial bind.
