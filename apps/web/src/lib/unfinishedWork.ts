import { authenticatedFetch } from "./identity";

const TIMEOUT_MS = 5000;

/**
 * Whether archiving *sessionId* would end a timer or other work its row doesn't show.
 * No clear answer counts as yes, except from an older server, which can't say.
 */
export async function hasUnfinishedWork(sessionId: string): Promise<boolean> {
  try {
    const res = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(sessionId)}/unfinished-work`,
      { signal: AbortSignal.timeout(TIMEOUT_MS) },
    );
    if (res.status === 404) return false;
    if (!res.ok) return true;
    const body = (await res.json()) as { working?: boolean };
    return body.working !== false;
  } catch {
    return true;
  }
}
