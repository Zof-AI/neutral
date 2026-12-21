import { type QueryClient, useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";
import { parseRoomAgentActivity, type RoomAgentActivity } from "./conversationItems";
import { nativeCodingAgentForHarness } from "./nativeCodingAgents";
import { zofRoutesAt, type RoomTags } from "./roomTags";
import type { ThirdEyeSituation } from "./zofThirdEye";

export type RoomAgentStatus = "working" | "idle" | "offline";

export interface RoomPerson {
  id: string;
  name: string;
  role: string | null;
}

export interface RoomAgent extends Partial<RoomAgentActivity> {
  key: string;
  name: string;
  harness: string;
  status: RoomAgentStatus;
  isDefault: boolean;
  addedByName: string | null;
  removable: boolean;
  /**
   * The viewer added this agent and it has work to pass on, so they may hand it off. For the
   * room's own agent that is its owner switching it.
   */
  canHandOff: boolean;
  /** It handed its work to another agent and takes no more turns. */
  handedOff: boolean;
  /** The key of the agent that took its work, when known. */
  handedTo?: string;
  /** Untagged messages reach it: the room's own agent, or whoever it was switched or handed to. */
  takesUntagged?: boolean;
  /** The agent's own session, sent only to the person who can open it. */
  sessionId?: string;
  /** The viewer added it or owns the room, so may stop its turn. */
  stoppable?: boolean;
}

export interface RoomAgentChoice {
  harness: string;
  name: string;
  /** Why the room's computer can't run it, e.g. "Not installed on Laptop". */
  blocked?: string;
  /** What it will ask in the room's mode, e.g. Codex in Manual. */
  note?: string;
}

/** What the room's owner or managers chose for the whole room. */
export interface RoomSettings {
  /** Share every agent's turn through the folder's remote, so conflicts show early. */
  push: boolean;
  /** The branch new agents start from; null starts them from the folder's branch. */
  base: string | null;
}

/** Who is in a shared room: people, coding agents, whether Zof answers, and agents one can add. */
export interface RoomMembers {
  people: RoomPerson[];
  agents: RoomAgent[];
  zof: boolean;
  addable: RoomAgentChoice[];
  settings?: RoomSettings;
  /** The room's folder on its computer, once an agent has needed a copy of it. */
  folder?: string | null;
  /** The viewer owns or manages the room, so may change its settings. */
  canManage?: boolean;
  /** The viewer owns the room, so may stop every agent at once. */
  canStopAll?: boolean;
  /** Waiting requests asked before this (epoch ms) expired when rooms were turned off. */
  requestsExpiredBefore?: number | null;
}

const nonEmpty = (value: unknown): value is string => typeof value === "string" && value !== "";

function roomAgentStatus(value: unknown): RoomAgentStatus {
  return value === "working" || value === "idle" ? value : "offline";
}

export function parseRoomAgent(raw: unknown): RoomAgent | null {
  if (raw === null || typeof raw !== "object") return null;
  const agent = raw as Record<string, unknown>;
  if (!nonEmpty(agent.key) || !nonEmpty(agent.name) || !nonEmpty(agent.harness)) return null;
  return {
    key: agent.key,
    name: agent.name,
    harness: agent.harness,
    status: roomAgentStatus(agent.status),
    isDefault: agent.default === true,
    addedByName: nonEmpty(agent.added_by_name) ? agent.added_by_name : null,
    removable: agent.removable === true,
    // The server shows the session only to the agent's adder, the one person who may hand off.
    // For the room's own agent that person is its owner, who may switch it; the server checks.
    canHandOff: agent.idle !== true && nonEmpty(agent.session_id),
    ...parseRoomAgentActivity(agent),
    stoppable: agent.stoppable === true,
    handedOff: agent.idle === true,
    ...(agent.idle === true && nonEmpty(agent.handed_to) && { handedTo: agent.handed_to }),
    ...(nonEmpty(agent.session_id) && { sessionId: agent.session_id }),
  };
}

function listOf<T>(value: unknown, parse: (raw: unknown) => T | null): T[] {
  return Array.isArray(value) ? value.flatMap((raw) => parse(raw) ?? []) : [];
}

function parseRoomSettings(raw: unknown): RoomSettings {
  const body = raw !== null && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
  return { push: body.push === true, base: nonEmpty(body.base) ? body.base : null };
}

/** Who untagged messages reach: the room's own agent, or the agent it was switched to. */
export function roomMainAgent(agents: readonly RoomAgent[]): RoomAgent | null {
  let main = agents.find((agent) => agent.isDefault) ?? null;
  const seen = new Set<string>();
  while (main?.handedOff && main.handedTo && !seen.has(main.key)) {
    seen.add(main.key);
    const next: string = main.handedTo;
    main = agents.find((agent) => agent.key === next) ?? main;
  }
  return main;
}

function withUntaggedTarget(agents: RoomAgent[]): RoomAgent[] {
  const main = roomMainAgent(agents);
  if (!main || main.handedOff) return agents;
  return agents.map((agent) => (agent === main ? { ...agent, takesUntagged: true } : agent));
}

export function parseRoomMembers(raw: unknown): RoomMembers | null {
  if (raw === null || typeof raw !== "object") return null;
  const body = raw as Record<string, unknown>;
  if (!Array.isArray(body.people) || !Array.isArray(body.agents)) return null;
  return {
    people: listOf(body.people, (person) => {
      if (person === null || typeof person !== "object") return null;
      const { id, name, role } = person as Record<string, unknown>;
      return nonEmpty(id) && nonEmpty(name)
        ? { id, name, role: nonEmpty(role) ? role : null }
        : null;
    }),
    agents: withUntaggedTarget(listOf(body.agents, parseRoomAgent)),
    zof: body.zof === true,
    addable: listOf(body.addable, (choice) => {
      if (choice === null || typeof choice !== "object") return null;
      const { harness, name, blocked, note } = choice as Record<string, unknown>;
      return nonEmpty(harness) && nonEmpty(name)
        ? { harness, name, ...(nonEmpty(blocked) && { blocked }), ...(nonEmpty(note) && { note }) }
        : null;
    }),
    settings: parseRoomSettings(body.settings),
    folder: nonEmpty(body.folder) ? body.folder : null,
    canManage: body.can_manage === true,
    canStopAll: body.can_stop_all === true,
    requestsExpiredBefore:
      typeof body.requests_expired_before === "string"
        ? Date.parse(body.requests_expired_before)
        : null,
  };
}

export const roomMembersKey = (sessionId: string) => ["room-members", sessionId] as const;

const membersPath = (sessionId: string) => `/v1/sessions/${encodeURIComponent(sessionId)}`;

/** The room's members, or ``null`` when this server has no shared rooms. */
export async function fetchRoomMembers(
  sessionId: string,
  signal?: AbortSignal,
): Promise<RoomMembers | null> {
  const response = await authenticatedFetch(`${membersPath(sessionId)}/members`, { signal });
  if (response.status === 404) return null;
  if (!response.ok) throw await apiErrorFromResponse(response);
  return parseRoomMembers(await response.json());
}

export async function addRoomAgent(
  sessionId: string,
  harness: string,
  name?: string,
): Promise<RoomAgent> {
  const response = await authenticatedFetch(`${membersPath(sessionId)}/agents`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ harness, ...(name && { name }) }),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  const agent = parseRoomAgent(await response.json());
  if (!agent) throw new Error("The server did not return the added agent.");
  return agent;
}

export async function removeRoomAgent(sessionId: string, key: string): Promise<void> {
  const response = await authenticatedFetch(
    `${membersPath(sessionId)}/agents/${encodeURIComponent(key)}`,
    { method: "DELETE" },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
}

/** Stop an agent's turn; it stays in the room with its work so far. */
export async function stopRoomAgent(sessionId: string, key: string): Promise<void> {
  const response = await authenticatedFetch(
    `${membersPath(sessionId)}/agents/${encodeURIComponent(key)}/stop`,
    { method: "POST" },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
}

/** Stop every working agent; throws naming any that couldn't be reached. */
export async function stopAllRoomAgents(
  sessionId: string,
  agents: readonly RoomAgent[],
): Promise<void> {
  const response = await authenticatedFetch(`${membersPath(sessionId)}/agents/stop`, {
    method: "POST",
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body = (await response.json()) as { failed?: unknown; reasons?: unknown };
  const failed = Array.isArray(body.failed) ? body.failed : [];
  if (failed.length === 0) return;
  // Older servers send no reasons; then only the names are known.
  const reasons =
    body.reasons !== null && typeof body.reasons === "object"
      ? (body.reasons as Record<string, unknown>)
      : {};
  const said = failed.map((key) => reasons[String(key)]).filter(nonEmpty);
  if (said.length === failed.length) throw new Error(said.join(" "));
  const names = failed.map((key) => agents.find((agent) => agent.key === key)?.name ?? String(key));
  throw new Error(`Couldn't stop ${names.join(" and ")}. Try again.`);
}

/** Change the room's settings; only its owner or managers may. */
export async function patchRoomSettings(
  sessionId: string,
  patch: Partial<RoomSettings>,
): Promise<RoomSettings> {
  const response = await authenticatedFetch(`${membersPath(sessionId)}/room-settings`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return parseRoomSettings(await response.json());
}

/** The Land run a press started or joined; its end event carries the same id. */
export interface RoomLandRun {
  landId: string;
  startedAt: string;
}

/** What one agent's work adds to the room's folder. */
export interface RoomLandingAgent {
  key: string;
  name: string;
  working: boolean;
  files: number;
  added: number;
  removed: number;
}

/** Work a person must OK before it lands without Zof's check. */
export interface RoomLandPreview {
  /** Sent back with Land, so only the work shown here can land; null when Zof checks it. */
  confirm: string | null;
  agents: RoomLandingAgent[];
  files: number;
  added: number;
  removed: number;
  /** The Land commit's message the person starts from. */
  message: string;
  /** Secret-looking files the agents changed, which Land leaves out. */
  withheld: string[];
}

const countOf = (value: unknown) => (typeof value === "number" ? value : 0);

function parseLandingAgent(raw: unknown): RoomLandingAgent | null {
  if (raw === null || typeof raw !== "object") return null;
  const { key, name, working, files, added, removed } = raw as Record<string, unknown>;
  if (!nonEmpty(key) || !nonEmpty(name)) return null;
  return {
    key,
    name,
    working: working === true,
    files: countOf(files),
    added: countOf(added),
    removed: countOf(removed),
  };
}

/** What a press of Land meets: a message (and unchecked work) to OK, a running Land, or Zof's check. */
export type RoomLandStart = RoomLandPreview | "running" | "checked";

/** Ask what Land would do; nothing is written. Work comes back only where Zof isn't connected. */
export async function previewRoomLand(sessionId: string): Promise<RoomLandStart> {
  const response = await authenticatedFetch(`${membersPath(sessionId)}/land/preview`, {
    method: "POST",
  });
  // A server without previews lands only what Zof checked.
  if (response.status === 404) return "checked";
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body = (await response.json()) as Record<string, unknown>;
  if (body.running === true) return "running";
  const message = typeof body.message === "string" ? body.message : "";
  // A server without one-commit Land sends no message, so Zof's check starts at once.
  if (!nonEmpty(body.confirm) && !message.trim()) return "checked";
  return {
    confirm: nonEmpty(body.confirm) ? body.confirm : null,
    message,
    agents: listOf(body.agents, parseLandingAgent),
    files: countOf(body.files),
    added: countOf(body.added),
    removed: countOf(body.removed),
    withheld: Array.isArray(body.withheld)
      ? body.withheld.filter((path): path is string => typeof path === "string")
      : [],
  };
}

/**
 * Start Land: Zof checks the agents' combined work, then it lands in the room's folder.
 * With *confirm*, the person OKed that preview and it lands without Zof's check.
 * *message* is the one Land commit's message; the server writes its default without one.
 * Null when the server didn't name the run, so its end can't be followed.
 */
export async function landRoom(
  sessionId: string,
  confirm?: string,
  message?: string,
): Promise<RoomLandRun | null> {
  const press = {
    ...(confirm && { confirm }),
    ...(message?.trim() && { message: message.trim() }),
  };
  const response = await authenticatedFetch(`${membersPath(sessionId)}/land`, {
    method: "POST",
    ...(Object.keys(press).length > 0 && {
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(press),
    }),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body: unknown = await response.json().catch(() => null);
  if (body === null || typeof body !== "object") return null;
  const { land_id: landId, started_at: startedAt } = body as Record<string, unknown>;
  return nonEmpty(landId) && nonEmpty(startedAt) ? { landId, startedAt } : null;
}

/** The server's code for a hand-off that would stop a background command. */
export const BACKGROUND_WORK_RUNNING = "background_work_running";
/** The server refused because the hand-off would end the agent's running turn. */
export const AGENT_WORKING = "agent_working";

/** The server's own cap on a hand-off brief; an edited brief over it is refused. */
export const HANDOFF_BRIEF_CAP = 12_000;

export interface HandoffDraft {
  brief: string;
  chars: number;
  tokens: number;
}

/** "4,210 characters · about 1,053 tokens", counted in code points as the server counts. */
export function briefSize(brief: string): {
  chars: number;
  tokens: number;
  line: string;
  over: boolean;
} {
  const chars = [...brief].length;
  const tokens = Math.ceil(chars / 4);
  const count = (n: number) => n.toLocaleString("en-US");
  return {
    chars,
    tokens,
    line: `${count(chars)} characters · about ${count(tokens)} tokens`,
    over: chars > HANDOFF_BRIEF_CAP,
  };
}

const handoffPath = (sessionId: string, key: string) =>
  `${membersPath(sessionId)}/agents/${encodeURIComponent(key)}/handoff`;

/** The brief the next agent would get, built by the server from the room's record. */
export async function fetchHandoffBrief(
  sessionId: string,
  key: string,
  withDiff: boolean,
  signal?: AbortSignal,
): Promise<HandoffDraft> {
  const response = await authenticatedFetch(
    `${handoffPath(sessionId, key)}?with_diff=${withDiff}`,
    { signal },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body: unknown = await response.json().catch(() => null);
  const { brief, chars, tokens } = (body ?? {}) as Record<string, unknown>;
  if (typeof brief !== "string" || typeof chars !== "number" || typeof tokens !== "number") {
    throw new Error("The server didn't send the brief. Try again.");
  }
  return { brief, chars, tokens };
}

export interface HandoffModel {
  id: string;
  name: string;
}

/** The models the room's computer confirms *harness* offers; the server checks again on Start. */
export async function fetchHandoffModels(
  sessionId: string,
  key: string,
  harness: string,
  signal?: AbortSignal,
): Promise<HandoffModel[]> {
  const response = await authenticatedFetch(
    `${handoffPath(sessionId, key)}/models?harness=${encodeURIComponent(harness)}`,
    { signal },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body: unknown = await response.json().catch(() => null);
  const models = (body as { models?: unknown } | null)?.models;
  return Array.isArray(models)
    ? models.flatMap((row: unknown) => {
        const { id, name } = (row ?? {}) as Record<string, unknown>;
        return nonEmpty(id) && nonEmpty(name) ? [{ id, name }] : [];
      })
    : [];
}

export interface HandoffStart {
  harness: string;
  /** One the room's computer confirmed; left out keeps the agent's default model. */
  model?: string;
  brief: string;
  withDiff: boolean;
  /** The person chose to end a command the agent still runs in the background. */
  stopBackground?: boolean;
  /** The person chose to end the agent's running turn. */
  stopTurn?: boolean;
}

/** The person's Start: checkpoint the agent's work and start the next agent on it. */
export async function postHandoff(
  sessionId: string,
  key: string,
  start: HandoffStart,
): Promise<void> {
  const response = await authenticatedFetch(handoffPath(sessionId, key), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      harness: start.harness,
      brief: start.brief,
      with_diff: start.withDiff,
      ...(start.model && { model: start.model }),
      ...(start.stopBackground && { stop_background: true }),
      ...(start.stopTurn && { stop_turn: true }),
    }),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
}

/** The server's code for a Start refused because the folder changed since its review. */
export const FOLDER_CHANGED = "folder_changed";

/** A Claude Code or Codex session on the person's own computer, as the CLI named it. */
export interface BringInPick {
  hostId: string;
  source: "claude" | "codex";
  sessionId: string;
}

export interface BringInFile {
  path: string;
  added: number | null;
  removed: number | null;
}

export interface BringInDraft {
  brief: string;
  sameRepo: boolean;
  /** Why only the brief can come in; null when the folder's files come too. */
  briefOnlyReason: string | null;
  files: BringInFile[];
  /** New or changed files that stay on the person's computer because they look like secrets. */
  withheld: string[];
  /** What the folder held when reviewed; Start copies exactly this or is refused. */
  tree: string | null;
}

const BRING_SOURCES = new Set(["claude", "codex"]);

/** The bring-in a room link asks to review, or null when the link names none. */
export function bringInPickFrom(params: URLSearchParams): BringInPick | null {
  const source = params.get("bring");
  const sessionId = params.get("session");
  const hostId = params.get("host");
  if (!source || !BRING_SOURCES.has(source) || !nonEmpty(sessionId) || !nonEmpty(hostId)) {
    return null;
  }
  return { hostId, source: source as BringInPick["source"], sessionId };
}

const bringInPath = (sessionId: string) => `${membersPath(sessionId)}/bring-in`;

const pickBody = (pick: BringInPick) => ({
  host_id: pick.hostId,
  source: pick.source,
  session_id: pick.sessionId,
});

/**
 * The brief and file listing the server builds from the session; nothing is stored. With
 * `briefOnly` the brief neither lists the files nor points to them, since none come.
 */
export async function fetchBringInPreview(
  sessionId: string,
  pick: BringInPick,
  signal?: AbortSignal,
  briefOnly = false,
): Promise<BringInDraft> {
  const response = await authenticatedFetch(`${bringInPath(sessionId)}/preview`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...pickBody(pick), ...(briefOnly ? { brief_only: true } : {}) }),
    signal,
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body = ((await response.json().catch(() => null)) ?? {}) as Record<string, unknown>;
  if (typeof body.brief !== "string")
    throw new Error("The server didn't send the brief. Try again.");
  const strings = (raw: unknown) =>
    Array.isArray(raw) ? raw.filter((item): item is string => typeof item === "string") : [];
  const count = (raw: unknown) => (typeof raw === "number" ? raw : null);
  const files = Array.isArray(body.files)
    ? body.files.flatMap((row: unknown) => {
        const { path, added, removed } = (row ?? {}) as Record<string, unknown>;
        return nonEmpty(path) ? [{ path, added: count(added), removed: count(removed) }] : [];
      })
    : [];
  return {
    brief: body.brief,
    sameRepo: body.same_repo === true,
    briefOnlyReason: typeof body.brief_only_reason === "string" ? body.brief_only_reason : null,
    files,
    withheld: strings(body.withheld),
    tree: nonEmpty(body.tree) ? body.tree : null,
  };
}

/** The signed-in person's Start: a new room agent begins on a copy of the reviewed work. */
export async function postBringIn(
  sessionId: string,
  pick: BringInPick,
  start: { brief: string; tree: string | null; briefOnly: boolean },
): Promise<void> {
  const response = await authenticatedFetch(bringInPath(sessionId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      ...pickBody(pick),
      harness: pick.source === "codex" ? "codex-native" : "claude-native",
      brief: start.brief,
      tree: start.briefOnly ? null : start.tree,
      brief_only: start.briefOnly,
    }),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
}

/** What each agent's work changes so far, by agent key. */
export type RoomWorkPaths = Record<string, string[]>;

export function parseRoomWorkPaths(raw: unknown): RoomWorkPaths {
  const body = raw !== null && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
  const paths = body.paths !== null && typeof body.paths === "object" ? body.paths : {};
  return Object.fromEntries(
    Object.entries(paths as Record<string, unknown>).map(([key, list]) => [
      key,
      Array.isArray(list) ? list.filter(nonEmpty) : [],
    ]),
  );
}

export const roomWorkKey = (sessionId: string) => ["room-work", sessionId] as const;

export async function fetchRoomWork(
  sessionId: string,
  signal?: AbortSignal,
): Promise<RoomWorkPaths> {
  const response = await authenticatedFetch(`${membersPath(sessionId)}/agents/work`, { signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return parseRoomWorkPaths(await response.json());
}

/** What each agent in the room is changing; read only while *enabled*. */
export function useRoomWork(sessionId: string | null | undefined, enabled: boolean): RoomWorkPaths {
  const { data } = useQuery({
    queryKey: roomWorkKey(sessionId ?? ""),
    queryFn: ({ signal }) => fetchRoomWork(sessionId!, signal),
    enabled: !!sessionId && enabled,
    staleTime: 15_000,
    retry: 1,
  });
  return data ?? {};
}

const AGENT_STATE: Record<RoomAgentStatus, string> = {
  working: "Working",
  idle: "Idle",
  offline: "Offline",
};

/** What an agent is doing, as every list of the room's agents says it. */
export function roomAgentState(agent: RoomAgent): string {
  return agent.handedOff ? "Handed off" : AGENT_STATE[agent.status];
}

/** Agents counted in the header: Zof counts as one when it answers in the room. */
export function roomAgentCount(members: RoomMembers): number {
  return members.agents.length + (members.zof ? 1 : 0);
}

const plural = (count: number, one: string, many: string) => `${count} ${count === 1 ? one : many}`;

export function roomMemberSummary(members: RoomMembers): string {
  const agents = roomAgentCount(members);
  return `${plural(members.people.length, "person", "people")} · ${plural(agents, "agent", "agents")}`;
}

/** The room's members, shared by the header, the composer and the typing line. */
export function useRoomMembers(sessionId: string | null | undefined): RoomMembers | null {
  return useRoomMembersState(sessionId).members;
}

/** The room's members, and whether a missing list means none, not yet, or couldn't be read. */
export function useRoomMembersState(sessionId: string | null | undefined): {
  members: RoomMembers | null;
  state: "ready" | "none" | "loading" | "failed";
} {
  const { data, isError } = useQuery({
    queryKey: roomMembersKey(sessionId ?? ""),
    queryFn: ({ signal }) => fetchRoomMembers(sessionId!, signal),
    enabled: !!sessionId,
    staleTime: 30_000,
    retry: 1,
  });
  if (data) return { members: data, state: "ready" };
  if (data === null || !sessionId) return { members: null, state: "none" };
  return { members: null, state: isError ? "failed" : "loading" };
}

/** Apply a live status to the cached members; an agent the cache doesn't know means re-read them. */
export function applyRoomAgentStatus(
  client: QueryClient,
  sessionId: string,
  agentKey: string,
  status: RoomAgentStatus,
): void {
  const key = roomMembersKey(sessionId);
  const members = client.getQueryData<RoomMembers | null>(key);
  if (!members) return;
  if (!members.agents.some((agent) => agent.key === agentKey)) {
    void client.invalidateQueries({ queryKey: key });
    return;
  }
  const next: RoomMembers = {
    ...members,
    agents: members.agents.map((agent) =>
      agent.key !== agentKey
        ? agent
        : status === "working"
          ? { ...agent, status }
          : { ...agent, status, activity: null, startedAt: null },
    ),
  };
  client.setQueryData(key, next);
}

/** Apply a live activity to the cached members; an agent it doesn't know changes nothing. */
export function applyRoomAgentActivity(
  client: QueryClient,
  sessionId: string,
  agentKey: string,
  activity: RoomAgentActivity,
): void {
  client.setQueryData<RoomMembers | null>(roomMembersKey(sessionId), (members) =>
    members?.agents.some((agent) => agent.key === agentKey)
      ? {
          ...members,
          agents: members.agents.map((agent) =>
            agent.key === agentKey ? { ...agent, ...activity } : agent,
          ),
        }
      : members,
  );
}

/** An agent in the room is working; its turn runs in its own session, not the room's. */
export function anyRoomAgentWorking(members: RoomMembers | null | undefined): boolean {
  return members?.agents.some((agent) => agent.status === "working") ?? false;
}

/** "Codex is typing…" for the room's working agents, or ``null`` when none is. */
export function roomTypingText(members: RoomMembers | null): string | null {
  const names = members?.agents.filter((agent) => agent.status === "working").map((a) => a.name);
  if (!names?.length) return null;
  const who =
    names.length === 1 ? names[0] : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
  return `${who} ${names.length === 1 ? "is" : "are"} typing…`;
}

/** Someone in the room the composer's "@" menu can name: Zof, an agent or a person. */
export interface RoomMention {
  id: string;
  name: string;
  kind: "zof" | "agent" | "person";
  /** The agent's harness, for its logo. */
  harness?: string;
  /** The person's id, for their initials color. */
  personId?: string;
  /** A short line after the name, e.g. what Zof does. */
  hint?: string;
  /** Offered only where a tag put in place of the typed ``@query`` would route. */
  routesAt?: (text: string, start: number, end: number) => boolean;
  /** Zof can't answer here: picking the row opens this invite card instead of inserting a tag. */
  invite?: ThirdEyeSituation;
}

/** Zof's row in the composer's "@" menu. */
export const ZOF_MENTION: RoomMention = {
  id: "zof",
  name: "Zof",
  kind: "zof",
  hint: "Check this change",
};

const NO_ROOM_MENTIONS: readonly RoomMention[] = [];

/** "@" menu rows for the room, or none when there is only one agent and one person to talk to. */
export function roomMentionTargets(members: RoomMembers | null): readonly RoomMention[] {
  if (!members) return NO_ROOM_MENTIONS;
  if (members.agents.length <= 1 && !members.zof && members.people.length <= 1)
    return NO_ROOM_MENTIONS;
  return [
    ...(members.zof ? [{ id: "zof", name: "Zof", kind: "zof" as const }] : []),
    ...members.agents.map((agent) => ({
      id: `agent:${agent.key}`,
      name: agent.name,
      kind: "agent" as const,
      harness: agent.harness,
    })),
    ...members.people.map((person) => ({
      id: `person:${person.id}`,
      name: person.name,
      kind: "person" as const,
      personId: person.id,
    })),
  ];
}

/** Zof's row where it can't answer yet, so people still discover it. */
export const ZOF_NOT_CONNECTED_HINT = "Not connected";

// Zof leads the menu in every native session so people discover it, even before it's connected.
function zofMentionRows(
  tags: RoomTags,
  sessionHarness: string | null | undefined,
  zofSituation: ThirdEyeSituation | null | undefined,
): RoomMention[] {
  if (!tags.native || sessionHarness === "zof") return [];
  // The room's zof: false is the server's word that no @Zof reaches Zof here.
  const invite = zofSituation ?? (tags.zof ? null : "server");
  if (invite) return [{ ...ZOF_MENTION, hint: ZOF_NOT_CONNECTED_HINT, invite }];
  // Connected, or not known yet (fails open, as the send path does).
  return [{ ...ZOF_MENTION, routesAt: (text, start, end) => zofRoutesAt(text, start, end, tags) }];
}

/**
 * Every "@" menu row the composer offers: Zof first, the room's agents or else the
 * session's own agent, then the room's people when there are others.
 */
export function composerMentionTargets(
  members: RoomMembers | null,
  sessionHarness: string | null | undefined,
  zofSituation?: ThirdEyeSituation | null,
): readonly RoomMention[] {
  const tags = roomTagsOf(members, sessionHarness);
  const zof = zofMentionRows(tags, sessionHarness, zofSituation);
  const native = nativeCodingAgentForHarness(sessionHarness);
  const agents: RoomMention[] = members?.agents.length
    ? members.agents.map((agent) => ({
        id: `agent:${agent.key}`,
        name: agent.name,
        kind: "agent",
        harness: agent.harness,
      }))
    : native && sessionHarness
      ? [
          {
            id: `agent:${sessionHarness}`,
            name: native.displayName,
            kind: "agent",
            harness: sessionHarness,
          },
        ]
      : [];
  // A lone person is the viewer, with nobody else to name.
  const people =
    members && members.people.length > 1
      ? roomMentionTargets(members).filter((member) => member.kind === "person")
      : [];
  return [...zof, ...agents, ...people];
}

/** What the server routes a session's tags by; see `routedTagSpans`. */
export function roomTagsOf(
  members: RoomMembers | null,
  sessionHarness: string | null | undefined,
): RoomTags {
  return {
    zof: members?.zof !== false && sessionHarness !== "zof",
    native: nativeCodingAgentForHarness(sessionHarness) !== undefined,
    agents: (members?.agents ?? []).map(({ key, name, harness, isDefault }) => ({
      key,
      name,
      harness,
      isDefault,
    })),
  };
}
