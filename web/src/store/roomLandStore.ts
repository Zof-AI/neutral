import { create } from "zustand";

import type { RoomLandEndedEvent } from "@/lib/events";

/** How a Land run ended, as its end event said. */
export type RoomLandEnd = Omit<RoomLandEndedEvent, "type" | "conversationId">;

interface RoomLandEnds {
  /** Keyed by room, run id and start, so an older run's end can't stand in for this one. */
  ends: Record<string, RoomLandEnd>;
}

const useRoomLandEnds = create<RoomLandEnds>(() => ({ ends: {} }));

const endKey = (room: string, run: { landId: string; startedAt: string }) =>
  `${room}\n${run.landId}\n${run.startedAt}`;

/** Record a Land run's end from the room's stream; repeats of the same run are ignored. */
export function recordRoomLandEnd(room: string, end: RoomLandEnd): void {
  const key = endKey(room, end);
  const { ends } = useRoomLandEnds.getState();
  if (ends[key]) return;
  useRoomLandEnds.setState({
    ends: {
      ...ends,
      [key]: {
        landId: end.landId,
        outcome: end.outcome,
        sentence: end.sentence,
        commit: end.commit,
        startedAt: end.startedAt,
      },
    },
  });
}

/** The end of one Land run in *room*, matched on its id and start, or null until it ends. */
export function useRoomLandEnd(
  room: string,
  run: { landId: string; startedAt: string } | null,
): RoomLandEnd | null {
  return useRoomLandEnds((s) => (run ? (s.ends[endKey(room, run)] ?? null) : null));
}

/** Forget every recorded end, e.g. between tests. */
export function clearRoomLandEnds(): void {
  useRoomLandEnds.setState({ ends: {} });
}
