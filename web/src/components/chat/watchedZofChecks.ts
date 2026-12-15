import { useEffect, useState } from "react";
import type { ZofCheck } from "@/lib/zofVerification";

// Checks shown running here. The running row and the result card are different components in
// different places, so what links them lives outside both.
const watchers = new Map<string, number>();
const lastWatchedAt = new Map<string, number>();

/** How soon a result must follow the running row to count as awaited. */
export const AWAITED_MS = 15_000;

/** Whoever shows a check running calls this, so its result knows somebody was there. */
export function useWatchChecks(checks: readonly (ZofCheck | null | undefined)[]): void {
  useEffect(() => {
    const running = checks.flatMap((check) => (check?.status === "running" ? [check.run_id] : []));
    for (const id of running) watchers.set(id, (watchers.get(id) ?? 0) + 1);
    return () => {
      for (const id of running) {
        const count = watchers.get(id);
        // Already used up by the result.
        if (count === undefined) continue;
        const left = count - 1;
        if (left > 0) watchers.set(id, left);
        else watchers.delete(id);
        lastWatchedAt.set(id, Date.now());
      }
    };
  }, [checks]);
}

function isAwaited(runId: string): boolean {
  if (watchers.has(runId)) return true;
  const at = lastWatchedAt.get(runId);
  return at !== undefined && Date.now() - at < AWAITED_MS;
}

/** Whether this result was awaited. Uses it up, so a card that mounts again stays calm. */
export function useAwaitedResult(check: ZofCheck): boolean {
  const running = check.status === "running";
  const [awaited] = useState(() => running || isAwaited(check.run_id));
  useEffect(() => {
    if (running) return;
    watchers.delete(check.run_id);
    lastWatchedAt.delete(check.run_id);
  }, [running, check.run_id]);
  return awaited;
}
