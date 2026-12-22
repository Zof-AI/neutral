import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

const requestUrl = (sessionId: string) =>
  `/v1/sessions/${encodeURIComponent(sessionId)}/edit-access-request`;

/** Whether the caller's request for edit access to a session is still waiting on its owner. */
export async function fetchEditAccessRequest(sessionId: string): Promise<boolean> {
  const res = await authenticatedFetch(requestUrl(sessionId));
  if (!res.ok) throw await apiErrorFromResponse(res);
  return ((await res.json()) as { pending: boolean }).pending;
}

/** Ask the session's owner, through their Inbox, for edit access. Repeats add nothing. */
export async function requestEditAccess(sessionId: string): Promise<void> {
  const res = await authenticatedFetch(requestUrl(sessionId), { method: "POST" });
  if (!res.ok) throw await apiErrorFromResponse(res);
}
