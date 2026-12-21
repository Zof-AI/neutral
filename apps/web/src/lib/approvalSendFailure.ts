import { ApiError } from "@/lib/sessionsApi";

/** Why an answer to a pending prompt didn't reach the server. */
export type ApprovalSendFailureReason = "offline" | "forbidden" | "owner" | "changed" | "failed";

/** A verdict the server didn't take. The card keeps it so Retry can send it again. */
export interface ApprovalSendFailure {
  reason: ApprovalSendFailureReason;
  /** The server's own sentence, when it says why this request can't take the answer. */
  detail?: string;
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
  meta?: Record<string, unknown>;
}

const STANDING_GRANTS = ["allow_auto_mode", "allow_all_edits", "allow_directories", "remember"];

/** Whether an approval also changes the mode, or allows later requests unasked. */
function grantsMoreThanThisRequest(
  content?: Record<string, unknown>,
  meta?: Record<string, unknown>,
): boolean {
  // An agent's own choice can be a lasting one; only the server knows which are.
  return (
    [...STANDING_GRANTS, "answer"].some((key) => Boolean(content?.[key])) || Boolean(meta?.persist)
  );
}

/**
 * Classifies a failed verdict POST: a 403 is a refused answer, a 404 or 409 means the server won't
 * take this answer for the request on the card, so sending it again won't help, and a network error is offline.
 * A 403 on a wider grant means only the owner may give it, so a plain approval is still open.
 */
export function approvalSendFailureReason(
  error: unknown,
  content?: Record<string, unknown>,
  meta?: Record<string, unknown>,
): ApprovalSendFailureReason {
  if (error instanceof ApiError) {
    if (error.status === 403) {
      return grantsMoreThanThisRequest(content, meta) ? "owner" : "forbidden";
    }
    return error.status === 404 || error.status === 409 ? "changed" : "failed";
  }
  if (typeof navigator !== "undefined" && navigator.onLine === false) return "offline";
  return error instanceof TypeError ? "offline" : "failed";
}

/** The reason a verdict failed, with the server's sentence when resending won't help. */
export function describeApprovalFailure(
  error: unknown,
  content?: Record<string, unknown>,
  meta?: Record<string, unknown>,
): Pick<ApprovalSendFailure, "reason" | "detail"> {
  const reason = approvalSendFailureReason(error, content, meta);
  return (reason === "changed" || reason === "owner" || reason === "forbidden") &&
    error instanceof ApiError
    ? { reason, detail: error.message }
    : { reason };
}
