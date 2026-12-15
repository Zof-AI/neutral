import { useEffect, useState } from "react";
import type { ZofCheck } from "@/lib/zofVerification";

// Checks somebody saw running here and whose result hasn't been shown yet. The running row and
// the result card are different components in different places, so the link lives outside both.
const watched = new Set<string>();

/** Whoever shows a check running calls this, so its result knows it was awaited. */
export function useWatchChecks(checks: readonly (ZofCheck | null | undefined)[]): void {
  useEffect(() => {
    for (const check of checks) if (check?.status === "running") watched.add(check.run_id);
  }, [checks]);
}

/** Whether this result was awaited. Uses it up, so a card that mounts again stays calm. */
export function useAwaitedResult(check: ZofCheck): boolean {
  const running = check.status === "running";
  const [awaited] = useState(() => running || watched.has(check.run_id));
  useEffect(() => {
    if (!running) watched.delete(check.run_id);
  }, [running, check.run_id]);
  return awaited;
}
