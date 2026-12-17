import { create } from "zustand";

import { type RoomRequestDecision, roomRequestDecisionItem } from "@/lib/roomRequestItems";

/** Decisions by request id, which is unique across rooms. */
const useRoomRequestDecisions = create<{ decisions: Record<string, RoomRequestDecision> }>(() => ({
  decisions: {},
}));

/** Keep a request's decision; the server records only one, so repeats are ignored. */
export function recordRoomRequestDecision(decision: RoomRequestDecision): void {
  const { decisions } = useRoomRequestDecisions.getState();
  if (decisions[decision.id]) return;
  useRoomRequestDecisions.setState({ decisions: { ...decisions, [decision.id]: decision } });
}

/** Keep the decisions among fetched room items, which may load before their request does. */
export function recordRoomRequestDecisionsFromItems(items: readonly unknown[]): void {
  for (const item of items) {
    if (item === null || typeof item !== "object") continue;
    const decision = roomRequestDecisionItem(item as Record<string, unknown>);
    if (decision) recordRoomRequestDecision(decision);
  }
}

export function useRoomRequestDecision(requestId: string): RoomRequestDecision | null {
  return useRoomRequestDecisions((state) => state.decisions[requestId] ?? null);
}

/** Forget every decision, e.g. between tests. */
export function clearRoomRequestDecisions(): void {
  useRoomRequestDecisions.setState({ decisions: {} });
}
