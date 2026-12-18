import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { ApiError } from "./sessionsApi";

const queued = new WeakMap<QueryClient, Set<string>>();

/** The viewer may not see this; asking again on every event only repeats the refusal. */
export function isForbidden(error: unknown): boolean {
  return error instanceof ApiError && error.status === 403;
}

/**
 * Reads a room query again without aborting a read in flight: a room read can take seconds, and
 * events that each restarted it kept the tab loading. Events during a read add one read after it.
 */
export function refreshRoomQuery(client: QueryClient, queryKey: QueryKey): void {
  const cache = client.getQueryCache();
  const query = cache.find({ queryKey, exact: true });
  if (!query || isForbidden(query.state.error)) return;
  if (query.state.fetchStatus !== "fetching") {
    void client.invalidateQueries({ queryKey, exact: true });
    return;
  }
  const waiting = queued.get(client) ?? new Set<string>();
  queued.set(client, waiting);
  const id = query.queryHash;
  if (waiting.has(id)) return;
  waiting.add(id);
  const unsubscribe = cache.subscribe((event) => {
    if (event.query !== query || query.state.fetchStatus === "fetching") return;
    unsubscribe();
    waiting.delete(id);
    if (event.type !== "removed") void client.invalidateQueries({ queryKey, exact: true });
  });
}
