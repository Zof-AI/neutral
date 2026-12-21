// Work in a shared room that hasn't landed: which agent, and which person's agent, changed
// each file. Read from the agents' own copies, not the room's folder.

import { type QueryClient, useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "./identity";
import { invalidateRoomActivity } from "./roomActivity";
import { type RoomMembers, roomMembersKey } from "./roomMembers";
import { isForbidden, refreshRoomQuery } from "./roomRefresh";
import { apiErrorFromResponse } from "./sessionsApi";

export type RoomFileChangeKind = "added" | "modified" | "deleted";

/** An agent with work in the room, and the person who added it. */
export interface RoomChangeAuthor {
  key: string;
  name: string;
  harness: string;
  addedBy: string | null;
  addedByName: string | null;
  /** The work listed, which an undo names so it never touches anything newer. */
  commit: string | null;
  /** The viewer added this agent and nobody else's work would be lost, so may put its files back. */
  canUndo: boolean;
  /** The server's reason undo is off for the viewer, shown on the disabled control. */
  undoBlocked?: string | null;
  files: number;
  /** Files past the server's listing limit. */
  more: number;
}

export interface RoomFileAuthor {
  key: string;
  change: RoomFileChangeKind;
  /** Null for a binary file. */
  additions: number | null;
  deletions: number | null;
  /** Differs whenever this agent's version of the file does. */
  version: string;
}

export interface RoomChangedFile {
  path: string;
  authors: RoomFileAuthor[];
}

export interface RoomChanges {
  authors: RoomChangeAuthor[];
  files: RoomChangedFile[];
  /** Agents whose work couldn't be read, and why. */
  unavailable: { key: string; name: string; reason: string }[];
  /** When the agents' copies were read; older when their computer is asleep. */
  asOf: string | null;
}

/** Whose changes to show: everyone's, one agent's, or those of every agent a person added. */
export type RoomAuthorFilter =
  { kind: "everyone" } | { kind: "agent"; key: string } | { kind: "person"; id: string };

const text = (value: unknown): value is string => typeof value === "string" && value !== "";
const count = (value: unknown): number | null =>
  typeof value === "number" && Number.isInteger(value) ? value : null;
const record = (value: unknown): Record<string, unknown> | null =>
  value !== null && typeof value === "object" ? (value as Record<string, unknown>) : null;
const rows = <T>(value: unknown, parse: (row: Record<string, unknown>) => T | null): T[] =>
  Array.isArray(value)
    ? value.flatMap((raw) => {
        const row = record(raw);
        const parsed = row && parse(row);
        return parsed === null ? [] : [parsed];
      })
    : [];

function changeKind(value: unknown): RoomFileChangeKind {
  return value === "added" || value === "deleted" ? value : "modified";
}

export function parseRoomChanges(raw: unknown): RoomChanges | null {
  const body = record(raw);
  if (!body || !Array.isArray(body.authors) || !Array.isArray(body.files)) return null;
  return {
    authors: rows(body.authors, (author) =>
      text(author.key) && text(author.name) && text(author.harness)
        ? {
            key: author.key,
            name: author.name,
            harness: author.harness,
            addedBy: text(author.added_by) ? author.added_by : null,
            addedByName: text(author.added_by_name) ? author.added_by_name : null,
            commit: text(author.commit) ? author.commit : null,
            canUndo: author.can_undo === true,
            undoBlocked: text(author.undo_blocked)
              ? author.undo_blocked
              : author.can_undo === true
                ? null
                : "You can't undo this agent's work.",
            files: count(author.files) ?? 0,
            more: count(author.more) ?? 0,
          }
        : null,
    ),
    files: rows(body.files, (file) => {
      if (!text(file.path)) return null;
      const authors = rows(file.authors, (author) =>
        text(author.key)
          ? {
              key: author.key,
              change: changeKind(author.change),
              additions: count(author.additions),
              deletions: count(author.deletions),
              version: text(author.version) ? author.version : "",
            }
          : null,
      );
      return authors.length > 0 ? { path: file.path, authors } : null;
    }),
    unavailable: rows(body.unavailable, (agent) =>
      text(agent.key) && text(agent.name)
        ? { key: agent.key, name: agent.name, reason: text(agent.reason) ? agent.reason : "" }
        : null,
    ),
    asOf: text(body.as_of) ? body.as_of : null,
  };
}

const changesPath = (room: string) => `/v1/sessions/${encodeURIComponent(room)}/changes`;

export const roomChangesKey = (room: string) => ["room-changes", room] as const;

export async function fetchRoomChanges(room: string, signal?: AbortSignal): Promise<RoomChanges> {
  const response = await authenticatedFetch(changesPath(room), { signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  const changes = parseRoomChanges(await response.json());
  if (!changes) throw new Error("The server's answer couldn't be read. Try again.");
  return changes;
}

/** How often to read again while an agent works, so its edits show before its turn ends. */
const WORKING_REFRESH_MS = 10_000;

/** The room's unlanded work; read only while *enabled*, and again as agents work. */
export function useRoomChanges(
  room: string | null | undefined,
  { enabled, working }: { enabled: boolean; working: boolean },
) {
  return useQuery({
    queryKey: roomChangesKey(room ?? ""),
    queryFn: ({ signal }) => fetchRoomChanges(room!, signal),
    enabled: !!room && enabled,
    staleTime: 5_000,
    refetchInterval: (query) =>
      working && !isForbidden(query.state.error) ? WORKING_REFRESH_MS : false,
    retry: (failures, error) => failures < 1 && !isForbidden(error),
  });
}

/** Reads the room's work again where it shows: a turn ended, work landed, or an agent left. */
export function invalidateRoomChanges(client: QueryClient, room: string): void {
  refreshRoomQuery(client, roomChangesKey(room));
  invalidateRoomActivity(client, room);
}

/** Applies an agent's live activity; once it moves on from editing, its file is written. */
export function refreshRoomAfterActivity(
  client: QueryClient,
  room: string,
  agentKey: string,
  apply: () => void,
): void {
  const before = client
    .getQueryData<RoomMembers | null>(roomMembersKey(room))
    ?.agents.find((agent) => agent.key === agentKey)?.activity;
  apply();
  const after = client
    .getQueryData<RoomMembers | null>(roomMembersKey(room))
    ?.agents.find((agent) => agent.key === agentKey)?.activity;
  if (before?.startsWith("editing ") && after !== before) invalidateRoomChanges(client, room);
}

export type RoomFileText =
  { before: string | null; after: string | null } | { unavailable: string };

const BINARY = "Binary file not shown";

/** One side of a file: its text, null where it doesn't exist, or undefined when it's binary. */
function side(raw: unknown): string | null | undefined {
  const revision = record(raw);
  if (!revision) throw new Error("The server's answer couldn't be read.");
  if (revision.missing === true) return null;
  return typeof revision.text === "string" ? revision.text : undefined;
}

/** A file as one agent's work left it, beside the version that work started from. */
export async function fetchRoomFileText(
  room: string,
  author: string,
  path: string,
  signal?: AbortSignal,
): Promise<RoomFileText> {
  const query = new URLSearchParams({ path, author });
  const response = await authenticatedFetch(`${changesPath(room)}/file?${query}`, { signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body = record(await response.json());
  const before = side(body?.before);
  const after = side(body?.after);
  if (before === undefined || after === undefined) return { unavailable: BINARY };
  return { before, after };
}

/** The most files one undo takes, as the server and the agent's computer allow. */
export const MAX_UNDO_FILES = 200;

/** Puts files in one agent's copy back to before its work; refused if they changed since. */
export async function undoRoomAgentWork(
  room: string,
  author: RoomChangeAuthor,
  paths: readonly string[],
): Promise<void> {
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(room)}/agents/${encodeURIComponent(author.key)}/undo`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ commit: author.commit, paths }),
    },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
}

/** An agent's name in a narrow space: the name it was given, else its kind, e.g. "Codex 2". */
export function shortAgentName(name: string): string {
  const given = name.split(" · ").at(1);
  return given ?? name.replace(/^Claude Code/, "Claude");
}

/** The agents a filter covers. */
export function filterAuthors(
  authors: readonly RoomChangeAuthor[],
  filter: RoomAuthorFilter,
): RoomChangeAuthor[] {
  return authors.filter(
    (author) =>
      filter.kind === "everyone" ||
      (filter.kind === "agent" ? author.key === filter.key : author.addedBy === filter.id),
  );
}

/** A file under a filter: the one agent whose version shows, and the others that changed it. */
export interface RoomShownFile {
  path: string;
  shown: RoomFileAuthor;
  others: string[];
}

export function shownFiles(changes: RoomChanges, filter: RoomAuthorFilter): RoomShownFile[] {
  const covered = new Set(filterAuthors(changes.authors, filter).map((author) => author.key));
  return changes.files.flatMap((file) => {
    const shown = file.authors.find((author) => covered.has(author.key));
    if (!shown) return [];
    const others = file.authors.filter((author) => author !== shown).map((author) => author.key);
    return [{ path: file.path, shown, others }];
  });
}

/** The people whose agents changed something, each once, in the authors' order. */
export function changePeople(authors: readonly RoomChangeAuthor[]): { id: string; name: string }[] {
  const people = new Map<string, string>();
  for (const { addedBy, addedByName } of authors) {
    if (addedBy && !people.has(addedBy)) people.set(addedBy, addedByName ?? addedBy);
  }
  return [...people].map(([id, name]) => ({ id, name }));
}

export const filterValue = (filter: RoomAuthorFilter): string =>
  filter.kind === "everyone"
    ? "everyone"
    : filter.kind === "agent"
      ? `agent:${filter.key}`
      : `person:${filter.id}`;

export function parseFilterValue(value: string): RoomAuthorFilter {
  if (value.startsWith("agent:")) return { kind: "agent", key: value.slice("agent:".length) };
  if (value.startsWith("person:")) return { kind: "person", id: value.slice("person:".length) };
  return { kind: "everyone" };
}
