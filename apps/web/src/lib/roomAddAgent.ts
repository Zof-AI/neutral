import { useEffect } from "react";

const listeners = new Map<string, Set<() => void>>();

/** Open the room's member list at "Add agent", from another part of the page. */
export function requestAddRoomAgent(room: string): void {
  listeners.get(room)?.forEach((open) => open());
}

/** Answer {@link requestAddRoomAgent} for this room while mounted; *open* must be stable. */
export function useAddRoomAgentRequests(room: string, open: () => void): void {
  useEffect(() => {
    const forRoom = listeners.get(room) ?? new Set();
    listeners.set(room, forRoom.add(open));
    return () => {
      forRoom.delete(open);
      if (forRoom.size === 0) listeners.delete(room);
    };
  }, [room, open]);
}
