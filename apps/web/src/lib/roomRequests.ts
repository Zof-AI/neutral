import { authenticatedFetch } from "./identity";
import type { RoomRequest } from "./roomRequestItems";
import { apiErrorFromResponse } from "./sessionsApi";

/** Decide a request; the server runs the message it stored, not anything sent from here. */
export async function decideRoomRequest(
  sessionId: string,
  request: Pick<RoomRequest, "id" | "digest">,
  decision: "approve" | "decline",
): Promise<"approved" | "declined"> {
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/requests/${encodeURIComponent(request.id)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decision, request_digest: request.digest }),
    },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return decision === "approve" ? "approved" : "declined";
}
