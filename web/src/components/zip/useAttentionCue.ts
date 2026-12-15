import { useEffect } from "react";
import { playZipCue } from "./zipSound";

// Requests already announced: a card that mounts again, such as on scrolling, stays quiet.
const announced = new Set<string>();

/** Sounds once when a request that waits for the person appears. */
export function useAttentionCue(requestId: string, waiting: boolean): void {
  useEffect(() => {
    if (!waiting || announced.has(requestId)) return;
    announced.add(requestId);
    playZipCue("attention");
  }, [requestId, waiting]);
}
