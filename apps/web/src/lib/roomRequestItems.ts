/** A teammate's message to someone else's agent, as the person who added it must see it. */
export interface RoomRequest {
  id: string;
  /** The message's own item, which this card shows in place of; null when the card doesn't say. */
  source: string | null;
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
  /** When it was asked, in Unix epoch milliseconds; NaN when the card doesn't say. */
  createdAt: number;
  /** Names exactly this request; an answer sends it back. */
  digest: string;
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
  // Its stored id is the server's word; the copy inside must agree with it.
  if (id !== item.id) return null;
  if (typeof raw.text !== "string" || !Array.isArray(raw.file_names)) return null;
  const expiresAt = typeof raw.expires_at === "string" ? Date.parse(raw.expires_at) : NaN;
  if (Number.isNaN(expiresAt) || !nonEmpty(raw.request_digest)) return null;
  return {
    id: id as string,
    source: nonEmpty(raw.source) ? raw.source : null,
    agentName: agentName as string,
    adder: adder as string,
    adderName: adderName as string,
    fromName: fromName as string,
    text: raw.text,
    files: raw.file_names.map((name: unknown) => (nonEmpty(name) ? name : "Unnamed file")),
    expiresAt,
    createdAt: typeof raw.created_at === "string" ? Date.parse(raw.created_at) : NaN,
    digest: raw.request_digest,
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
