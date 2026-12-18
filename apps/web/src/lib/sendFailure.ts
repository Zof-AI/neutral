import { ApiError } from "./sessionsApi";
import { isNetworkFailure } from "./serverRestart";

// Mirrors the server's ErrorCode.RUNNER_UNAVAILABLE (zof_neutral/errors.py) —
// the 503 returned by POST /events when a host-bound runner never connects
// within the connect-grace + relaunch window.
const RUNNER_UNAVAILABLE_CODE = "runner_unavailable";
export const SERVER_UNREACHABLE_CODE = "server_unreachable";
/** For a send that is safe to repeat: it never left, or the server drops duplicates. */
export const SERVER_UNREACHABLE_RETRY =
  "Couldn't reach the server. Try again once Neutral reconnects.";

// Replace only the server's no-context fallback; preserve phase-specific detail.
const RUNNER_UNAVAILABLE_TERSE_MESSAGE = "No runner bound for session";

/**
 * Turn a thrown send failure into user-facing banner text + a code.
 *
 * Keep the runner-unavailable code and any phase-specific detail. Replace
 * only the server's no-context message with friendly copy.
 */
export function describeSendFailure(err: unknown): { message: string; code: string } {
  if (err instanceof ApiError && err.code === RUNNER_UNAVAILABLE_CODE) {
    const informative = err.message && err.message !== RUNNER_UNAVAILABLE_TERSE_MESSAGE;
    return {
      message: informative
        ? err.message
        : "The runner didn't come online in time. Please try again.",
      code: RUNNER_UNAVAILABLE_CODE,
    };
  }
  if (isNetworkFailure(err)) {
    // The browser's own text ("Failed to fetch") names no cause and no next step.
    return {
      message:
        "Couldn't reach the server. Check this chat once Neutral reconnects, then try again.",
      code: SERVER_UNREACHABLE_CODE,
    };
  }
  if (err instanceof ApiError) {
    return { message: err.message, code: err.code ?? "" };
  }
  return { message: err instanceof Error ? err.message : String(err), code: "" };
}
