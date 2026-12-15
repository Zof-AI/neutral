import { useEffect } from "react";
import { takeFreshRequest } from "@/lib/freshRequests";
import { playZipCue } from "./zipSound";

/** Sounds once when a request that just arrived waits for this person. */
export function useAttentionCue(requestId: string, waitsForMe: boolean): void {
  useEffect(() => {
    if (waitsForMe && takeFreshRequest(requestId)) playZipCue("attention");
  }, [requestId, waitsForMe]);
}
