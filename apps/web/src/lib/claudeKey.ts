/**
 * Client for ``/v1/connections/claude``: a person's own Claude API key for Claude Code in
 * their own sandboxes. The key is sent once when saved and never read back.
 */

import { authenticatedFetch } from "./identity";

/** Shape of ``GET /v1/connections/claude/status``. */
export interface ClaudeKeyStatus {
  /** Whether this server lets people save their own key. */
  enabled: boolean;
  /** Whether the current person has saved one. */
  connected: boolean;
  /** Unix epoch seconds it was last saved, or null. */
  connected_at: number | null;
  /** Sandbox providers where Claude Code couldn't sign in for this person; absent on older servers. */
  sandboxes_without_claude?: string[];
}

const BASE = "/v1/connections/claude";

/** Fetch whether the current person has saved a key. */
export async function fetchClaudeKeyStatus(): Promise<ClaudeKeyStatus> {
  const res = await authenticatedFetch(`${BASE}/status`);
  if (!res.ok) throw new Error(`Claude key status failed: ${res.status}`);
  return (await res.json()) as ClaudeKeyStatus;
}

/** Save the key; resolves to the server's reason when it refuses it. */
export async function saveClaudeKey(
  apiKey: string,
): Promise<{ ok: true } | { ok: false; reason: string }> {
  const res = await authenticatedFetch(BASE, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ api_key: apiKey }),
  });
  if (res.ok) return { ok: true };
  let reason = "Couldn't save the key. Try again.";
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string") reason = body.detail;
  } catch {
    // Keep the generic reason when the body isn't JSON.
  }
  return { ok: false, reason };
}

/** Remove the current person's key. */
export async function removeClaudeKey(): Promise<void> {
  const res = await authenticatedFetch(BASE, { method: "DELETE" });
  if (!res.ok) throw new Error(`Removing the Claude key failed: ${res.status}`);
}
