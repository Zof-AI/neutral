import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

/** A teammate's message to someone else's agent, as the person who added it must see it. */
export interface RoomRequest {
  id: string;
  agentName: string;
  /** The only person who can decide. */
  adder: string;
  adderName: string;
  fromName: string;
  /** Exactly what runs on an approval. */
  text: string;
  files: string[];
  /** Unix epoch milliseconds. */
  expiresAt: number;
}

export type RoomRequestStatus = "approved" | "declined" | "expired" | "void";

/** The one decision a request gets. */
export interface RoomRequestDecision {
  id: string;
  status: RoomRequestStatus;
  /** Why it can't run, when nobody decided it. */
  reason: string | null;
}

const STATUSES: readonly unknown[] = ["approved", "declined", "expired", "void"];
const nonEmpty = (value: unknown): value is string => typeof value === "string" && value !== "";

function resourceOf(item: Record<string, unknown>, event: string): Record<string, unknown> | null {
  if (item.type !== "resource_event" || item.event_type !== event) return null;
  const { resource } = item;
  return resource !== null && typeof resource === "object" && !Array.isArray(resource)
    ? (resource as Record<string, unknown>)
    : null;
}

/** A stored request item; one that can't be shown in full is dropped, so it can't be approved. */
export function roomRequestItem(item: Record<string, unknown>): RoomRequest | null {
  const raw = resourceOf(item, "neutral.room.request");
  if (!raw) return null;
  const { id, agent_name: agentName, adder, adder_name: adderName, from_name: fromName } = raw;
  if (![id, agentName, adder, adderName, fromName].every(nonEmpty)) return null;
  if (typeof raw.text !== "string" || !Array.isArray(raw.files)) return null;
  const expiresAt = typeof raw.expires_at === "string" ? Date.parse(raw.expires_at) : NaN;
  if (Number.isNaN(expiresAt)) return null;
  return {
    id: id as string,
    agentName: agentName as string,
    adder: adder as string,
    adderName: adderName as string,
    fromName: fromName as string,
    text: raw.text,
    files: raw.files.map((file: unknown) => {
      const name = (file as Record<string, unknown> | null)?.filename;
      return nonEmpty(name) ? name : "Unnamed file";
    }),
    expiresAt,
  };
}

export function roomRequestDecisionItem(item: Record<string, unknown>): RoomRequestDecision | null {
  const raw = resourceOf(item, "neutral.room.request_decided");
  if (!raw || !nonEmpty(raw.id) || !STATUSES.includes(raw.status)) return null;
  return {
    id: raw.id,
    status: raw.status as RoomRequestStatus,
    reason: nonEmpty(raw.reason) ? raw.reason : null,
  };
}

/** Decide a request; the server runs the message it stored, not anything sent from here. */
export async function decideRoomRequest(
  sessionId: string,
  requestId: string,
  decision: "approve" | "decline",
): Promise<"approved" | "declined"> {
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/requests/${encodeURIComponent(requestId)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decision }),
    },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return decision === "approve" ? "approved" : "declined";
}
