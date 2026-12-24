import { useEffect } from "react";

import { runInIdleSlices } from "@/lib/idleWork";

/**
 * Starts the shared diff workers as `useWarmSharedDiffWorkers` does, from a surface that opens
 * with the app: their library, a large one, is only asked for once the browser is idle.
 */
export function useWarmDiffWorkersLater(): void {
  useEffect(() => {
    let left = false;
    let stopWarming = () => {};
    const stopWaiting = runInIdleSlices(() => {
      void import("./sharedDiffWorkers").then(
        ({ warmSharedDiffWorkers }) => {
          if (!left) stopWarming = warmSharedDiffWorkers();
        },
        // Only a head start: a review loads the workers itself.
        () => {},
      );
      return true;
    });
    return () => {
      left = true;
      stopWaiting();
      stopWarming();
    };
  }, []);
}
