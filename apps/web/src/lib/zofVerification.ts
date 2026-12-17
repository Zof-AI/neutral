import type { QueryClient } from "@tanstack/react-query";
import { authenticatedFetch, getIdentityStatus } from "./identity";
import { getZofNeutralHostGeneration, getZofNeutralServerIdentity } from "./host";
import type { ReplyQuote } from "./replyDraft";
import { apiErrorFromResponse } from "./sessionsApi";

export const ZOF_CHECK_COMMAND = "@Zof, check this";

/** The Control Plane's policy decision on a check; Neutral never computes one. */
export interface ZofPolicyVerdict {
  verdict: "pass" | "hold" | "block";
  source: "control_plane";
  decided_at: string;
  decision_id?: string | null;
}

export interface ZofCheck {
  source_item_id: string;
  result_item_id?: string | null;
  legacy_answer_item_id?: string | null;
  repo: string;
  commit: string;
  run_id: string;
  status: "running" | "passed" | "failed" | "inconclusive";
  order_id?: string | null;
  ledger_entries?: { charge_id: string; amount_cents: number; currency: string }[];
  reason?: string | null;
  verification_run_id?: string | null;
  bundle_sha256?: string | null;
  ledger_charges?: number | null;
  duplicate_charges?: number | null;
  /** `null` until a Control Plane decision fills it; `status` stays the verifier's result. */
  policy_verdict?: ZofPolicyVerdict | null;
}

/**
 * The one GitHub commit a message posts, matching the server's whole-link boundaries,
 * including ordinary Markdown link destinations. The workspace decides on check whether
 * its repository is connected.
 */
export function postedCommit(text: string): { repo: string; commit: string } | null {
  const links = text.matchAll(
    /(?:^|[ \t\r\n\f\v([<"'\x60])https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/commit\/([0-9a-f]{40})(?=$|[ \t\r\n\f\v)\]>"'\x60]|[.,;:!](?:$|[ \t\r\n\f\v]))/gi,
  );
  let found: { repo: string; commit: string } | null = null;
  for (const [, repo, commit] of links) {
    const next = { repo: repo!.toLowerCase(), commit: commit!.toLowerCase() };
    if (found && (found.repo !== next.repo || found.commit !== next.commit)) return null;
    found = next;
  }
  return found;
}

export function zofCommandTarget(
  text: string,
  quotes: readonly Pick<ReplyQuote, "before" | "sourceItemId">[],
  enabled: boolean | undefined,
  hasOtherContext: boolean,
): { itemId: string } | { error: string } | null {
  const authored = [...quotes.map((quote) => quote.before.trim()), text.trim()].filter(Boolean);
  if (!authored.some((part) => part.toLowerCase() === ZOF_CHECK_COMMAND.toLowerCase())) return null;
  if (!enabled) return { error: "Zof verification is unavailable in this session." };
  if (hasOtherContext || authored.length !== 1) {
    return {
      error: "Send the check with only one quoted message and no attachments or other context.",
    };
  }
  const quote = quotes.length === 1 ? quotes[0] : undefined;
  if (!quote?.sourceItemId) {
    return {
      error:
        "Select a posted change, choose Reply, and send @Zof, check this. You can also use the action on the message.",
    };
  }
  return { itemId: quote.sourceItemId };
}

export function zofCheckViewer() {
  const identity = getIdentityStatus();
  return JSON.stringify([
    getZofNeutralServerIdentity() ?? getZofNeutralHostGeneration(),
    identity.kind,
    identity.kind === "signedIn" ? identity.userId : null,
  ]);
}

export const zofCheckItemKey = (sessionId: string, itemId: string) =>
  ["zof-check", sessionId, itemId] as const;

export const zofCheckKey = (sessionId: string, itemId: string, viewer = zofCheckViewer()) =>
  [...zofCheckItemKey(sessionId, itemId), viewer] as const;

async function requestCheck(
  sessionId: string,
  itemId: string,
  method: "GET" | "POST",
  signal?: AbortSignal,
) {
  const path = `/v1/sessions/${encodeURIComponent(sessionId)}/items/${encodeURIComponent(itemId)}/zof-check`;
  const response = await authenticatedFetch(path, { method, signal });
  if (method === "GET" && response.status === 404) return null;
  if (!response.ok) throw await apiErrorFromResponse(response);
  const check = (await response.json()) as ZofCheck | null;
  if (check?.source_item_id !== itemId || typeof check.repo !== "string")
    throw new Error("The Zof receipt does not match this message.");
  return check;
}

export function getZofCheck(sessionId: string, itemId: string, signal?: AbortSignal) {
  return requestCheck(sessionId, itemId, "GET", signal);
}

/** Share one submission between the message action and either composer. */
export async function startZofCheck(
  client: QueryClient,
  sessionId: string,
  itemId: string,
): Promise<ZofCheck> {
  const key = zofCheckKey(sessionId, itemId);
  const existing = client.getQueryState<ZofCheck | null>(key);
  if (
    existing?.status === "success" &&
    existing.data &&
    existing.fetchStatus === "idle" &&
    !existing.isInvalidated
  )
    return existing.data;
  return client.fetchQuery({
    queryKey: ["start", ...key],
    staleTime: 0,
    retry: false,
    queryFn: async () => {
      await client.cancelQueries({ queryKey: key, exact: true });
      const submitted = (await requestCheck(sessionId, itemId, "POST"))!;
      // A repeated start may return a terminal run. Authenticate its receipt through
      // the same item-scoped read used for history before putting it on screen.
      const check =
        submitted.status === "running" ? submitted : await getZofCheck(sessionId, itemId);
      if (!check) throw new Error("The Zof receipt does not match this message.");
      client.setQueryData(key, check);
      return check;
    },
  });
}
