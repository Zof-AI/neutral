import { ApiError } from "@/lib/sessionsApi";

/** Why an answer to a pending prompt didn't reach the server. */
export type ApprovalSendFailureReason = "offline" | "forbidden" | "changed" | "failed";

/** A verdict the server didn't take. The card keeps it so Retry can send it again. */
export interface ApprovalSendFailure {
  reason: ApprovalSendFailureReason;
  /** The server's own sentence, when it says why this request can't take the answer. */
  detail?: string;
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
  meta?: Record<string, unknown>;
}

/**
 * Classifies a failed verdict POST: a 403 is a read-only viewer, a 404 or 409 means the server won't
 * take this answer for the request on the card, so sending it again won't help, and a network error is offline.
 */
export function approvalSendFailureReason(error: unknown): ApprovalSendFailureReason {
  if (error instanceof ApiError) {
    if (error.status === 403) return "forbidden";
    return error.status === 404 || error.status === 409 ? "changed" : "failed";
  }
  if (typeof navigator !== "undefined" && navigator.onLine === false) return "offline";
  return error instanceof TypeError ? "offline" : "failed";
}

/** The reason a verdict failed, with the server's sentence when resending won't help. */
export function describeApprovalFailure(
  error: unknown,
): Pick<ApprovalSendFailure, "reason" | "detail"> {
  const reason = approvalSendFailureReason(error);
  return reason === "changed" && error instanceof ApiError
    ? { reason, detail: error.message }
    : { reason };
}
