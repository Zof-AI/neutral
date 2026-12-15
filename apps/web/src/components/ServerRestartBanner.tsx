import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { authenticatedFetch } from "@/lib/identity";
import { queryRetryDelay } from "@/lib/queryRetry";
import {
  SERVER_ANSWER_EVENT,
  SERVER_RECONNECTED_MESSAGE,
  SERVER_RESTART_EVENT,
  SERVER_RESTART_MESSAGE,
} from "@/lib/serverRestart";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";

/** How long a dropped live connection may stay down before the banner says so. */
export const OUTAGE_DEBOUNCE_MS = 2_500;
/** How long "Reconnected" stays up once the server answers again. */
export const RECONNECTED_NOTICE_MS = 2_000;
const PROBE_TIMEOUT_MS = 5_000;

/** The live connection whose drops can mean the server is gone. */
export interface ConnectionStatusSource {
  isConnected: () => boolean;
  subscribeStatus: (listener: () => void) => () => void;
}

type BannerState = "online" | "offline" | "reconnected";

/** Whether the server answers its liveness check within the deadline. */
async function serverAnswers(signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return false;
  const probeController = new AbortController();
  const stop = () => probeController.abort();
  signal.addEventListener("abort", stop, { once: true });
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<false>((resolve) => {
    timeout = setTimeout(() => {
      resolve(false);
      probeController.abort();
    }, PROBE_TIMEOUT_MS);
  });
  try {
    const probe = async () => {
      // No session parameters: this existing liveness check does no database reads.
      const response = await authenticatedFetch("/health", { signal: probeController.signal });
      if (probeController.signal.aborted) return false;
      await response.body?.cancel();
      return response.ok;
    };
    // Host fetchers and body cancellation need not settle when aborted.
    return await Promise.race([probe(), deadline]);
  } catch {
    return false;
  } finally {
    clearTimeout(timeout);
    signal.removeEventListener("abort", stop);
  }
}

/**
 * Say when the server can't be reached, keep checking, and refresh the app when it
 * returns. An outage is noticed either from sustained failed reads or from the live
 * updates connection dropping and the server then not answering; drops shorter than
 * {@link OUTAGE_DEBOUNCE_MS} show nothing.
 */
export function ServerRestartBanner({
  connection = sessionUpdatesSocket,
}: {
  connection?: ConnectionStatusSource;
} = {}) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<BannerState>("online");
  const stateRef = useRef<BannerState>("online");
  stateRef.current = state;
  const failureGeneration = useRef(0);
  const failuresInARow = useRef(0);
  const retryNow = useRef<() => void>(() => {});

  const recovered = useCallback(() => {
    if (stateRef.current !== "offline") return;
    stateRef.current = "reconnected";
    failuresInARow.current = 0;
    setState("reconnected");
    // Reads that succeeded or recovered on their own need no extra request.
    void queryClient.invalidateQueries({
      predicate: (query) => query.state.status === "error" || query.state.fetchFailureCount > 0,
    });
  }, [queryClient]);

  // Sustained failed reads.
  useEffect(() => {
    const onRestart = () => {
      failureGeneration.current += 1;
      failuresInARow.current += 1;
      if (failuresInARow.current >= 3) setState("offline");
    };
    const onAnswer = () => {
      failuresInARow.current = 0;
    };
    window.addEventListener(SERVER_RESTART_EVENT, onRestart);
    window.addEventListener(SERVER_ANSWER_EVENT, onAnswer);
    return () => {
      window.removeEventListener(SERVER_RESTART_EVENT, onRestart);
      window.removeEventListener(SERVER_ANSWER_EVENT, onAnswer);
    };
  }, []);

  // The live updates connection: a drop that outlasts the debounce, with the server
  // not answering, is an outage; the connection coming back ends one.
  useEffect(() => {
    let wasConnected = connection.isConnected();
    let debounce: ReturnType<typeof setTimeout> | undefined;
    const stopped = new AbortController();
    const onStatus = () => {
      const connected = connection.isConnected();
      if (connected === wasConnected) return;
      wasConnected = connected;
      clearTimeout(debounce);
      if (connected) {
        recovered();
        return;
      }
      debounce = setTimeout(async () => {
        if (connection.isConnected()) return;
        const back = await serverAnswers(stopped.signal);
        if (!stopped.signal.aborted && !back && !connection.isConnected()) setState("offline");
      }, OUTAGE_DEBOUNCE_MS);
    };
    const unsubscribe = connection.subscribeStatus(onStatus);
    return () => {
      stopped.abort();
      clearTimeout(debounce);
      unsubscribe();
    };
  }, [connection, recovered]);

  // While offline, keep checking with backoff; "Retry now" checks at once.
  useEffect(() => {
    if (state !== "offline") return;
    const stopped = new AbortController();
    let checking = false;
    let attempts = 1;
    let timer: ReturnType<typeof setTimeout>;
    const schedule = () => {
      clearTimeout(timer);
      timer = setTimeout(() => void check(), queryRetryDelay(attempts, null));
    };
    const check = async () => {
      if (checking) return;
      checking = true;
      const generation = failureGeneration.current;
      const back = await serverAnswers(stopped.signal);
      checking = false;
      if (stopped.signal.aborted) return;
      if (back && generation === failureGeneration.current) {
        recovered();
      } else {
        attempts += 1;
        schedule();
      }
    };
    retryNow.current = () => {
      clearTimeout(timer);
      attempts = 1;
      void check();
    };
    schedule();
    return () => {
      stopped.abort();
      clearTimeout(timer);
      retryNow.current = () => {};
    };
  }, [state, recovered]);

  useEffect(() => {
    if (state !== "reconnected") return;
    const timer = setTimeout(() => setState("online"), RECONNECTED_NOTICE_MS);
    return () => clearTimeout(timer);
  }, [state]);

  if (state === "online") return null;
  // The notice never blocks clicks on what it covers; only its button takes them.
  return (
    <div className="pointer-events-none fixed top-3 left-1/2 z-50 flex -translate-x-1/2 items-center gap-2 rounded-full border border-border bg-background px-4 py-2 text-sm shadow-md">
      <span role="status" className="flex items-center gap-2">
        {state === "offline" && <Spinner aria-hidden className="size-3.5" />}
        {state === "offline" ? SERVER_RESTART_MESSAGE : SERVER_RECONNECTED_MESSAGE}
      </span>
      {state === "offline" && (
        <button
          type="button"
          className="pointer-events-auto ml-1 rounded-full px-2 py-0.5 font-medium underline-offset-2 hover:underline focus-visible:outline-2"
          onClick={() => retryNow.current()}
        >
          Retry now
        </button>
      )}
    </div>
  );
}
