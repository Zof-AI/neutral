// A shared room's activity: who changed, landed, handed off or undid what, newest first.

import { type QueryClient, useInfiniteQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "./identity";
import { isForbidden, refreshRoomQuery } from "./roomRefresh";
import { apiErrorFromResponse } from "./sessionsApi";

const KINDS = [
  "changed",
  "conflict",
  "conflict_cleared",
  "landed",
  "land_stopped",
  "handed_off",
  "undone",
] as const;
export type RoomActivityKind = (typeof KINDS)[number];

export interface RoomActivityEntry {
  id: string;
  /** Unix seconds. */
  at: number;
  kind: RoomActivityKind;
  /** Who did it, or who added the agent that did. */
  person: string | null;
  agents: { key: string; name: string; harness: string | null }[];
  files: { path: string; additions: number | null; deletions: number | null }[];
  /** Files past the ones listed. */
  moreFiles: number;
  commit: string | null;
  branch: string | null;
}

export interface RoomActivityPage {
  entries: RoomActivityEntry[];
  /** Where older entries start; null at the room's beginning. */
  next: string | null;
}

const text = (value: unknown): value is string => typeof value === "string" && value !== "";
const orNull = (value: unknown): string | null => (text(value) ? value : null);
const count = (value: unknown): number | null =>
  typeof value === "number" && Number.isInteger(value) ? value : null;
const rows = (value: unknown): Record<string, unknown>[] =>
  Array.isArray(value) ? value.filter((row) => row !== null && typeof row === "object") : [];

export function parseRoomActivity(raw: unknown): RoomActivityPage | null {
  const body = raw !== null && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
  if (!body || !Array.isArray(body.entries)) return null;
  return {
    entries: rows(body.entries).flatMap((entry) => {
      // A newer server may send a kind this page can't word; leave it out.
      const kind = KINDS.find((known) => known === entry.kind);
      const at = count(entry.at);
      if (!kind || !text(entry.id) || at === null) return [];
      return {
        id: entry.id,
        at,
        kind,
        person: orNull(entry.person),
        agents: rows(entry.agents).flatMap(({ key, name, harness }) =>
          text(key) && text(name) ? { key, name, harness: orNull(harness) } : [],
        ),
        files: rows(entry.files).flatMap(({ path, additions, deletions }) =>
          text(path) ? { path, additions: count(additions), deletions: count(deletions) } : [],
        ),
        moreFiles: count(entry.more_files) ?? 0,
        commit: orNull(entry.commit),
        branch: orNull(entry.branch),
      };
    }),
    next: orNull(body.next),
  };
}

export async function fetchRoomActivity(
  room: string,
  after: string | null,
  signal?: AbortSignal,
): Promise<RoomActivityPage> {
  const query = after === null ? "" : `?${new URLSearchParams({ after })}`;
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(room)}/activity${query}`,
    { signal },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  const page = parseRoomActivity(await response.json());
  if (!page) throw new Error("The server's answer couldn't be read. Try again.");
  return page;
}

export const roomActivityKey = (room: string) => ["room-activity", room] as const;

/** Conflict checks finish after a turn and send no event of their own. */
const REFRESH_MS = 20_000;

export function useRoomActivity(room: string, active: boolean) {
  return useInfiniteQuery({
    queryKey: roomActivityKey(room),
    queryFn: ({ pageParam, signal }) => fetchRoomActivity(room, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next,
    enabled: active,
    staleTime: 5_000,
    refetchInterval: (query) => (isForbidden(query.state.error) ? false : REFRESH_MS),
    retry: (failures, error) => failures < 1 && !isForbidden(error),
  });
}

export function invalidateRoomActivity(client: QueryClient, room: string): void {
  refreshRoomQuery(client, roomActivityKey(room));
}

const listed = (names: readonly string[]): string =>
  names.length < 2 ? (names[0] ?? "") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
const files = (total: number) => `${total.toLocaleString()} ${total === 1 ? "file" : "files"}`;

/** The entry in one sentence, e.g. "Codex changed 3 files". */
export function activitySentence(entry: RoomActivityEntry): string {
  const agents = listed(entry.agents.map((agent) => agent.name)) || "An agent";
  const person = entry.person ?? "Someone";
  const total = entry.files.length + entry.moreFiles;
  switch (entry.kind) {
    case "changed":
      return `${agents} changed ${files(total)}`;
    case "conflict":
      return `${agents} changed the same lines`;
    case "conflict_cleared":
      return "The agents' changes no longer conflict";
    case "landed":
      return `${person} landed the work of ${entry.agents.length > 0 ? agents : "the agents"}`;
    case "land_stopped":
      return "Land didn't finish. Zof said why in the chat.";
    case "handed_off":
      return `${person} handed ${entry.agents[0]?.name ?? "an agent"}'s work to ${
        entry.agents[1]?.name ?? "another agent"
      }`;
    case "undone":
      return `${person} undid ${agents}'s changes to ${files(total)}`;
  }
}

/** The quiet line under the sentence: whose agent it is, or where the work landed. */
export function activityDetail(entry: RoomActivityEntry): string | null {
  if (entry.kind === "changed" && entry.person) return `Added by ${entry.person}`;
  if (entry.kind === "landed")
    return [entry.branch && `on ${entry.branch}`, entry.commit].filter(Boolean).join(" · ") || null;
  return null;
}
