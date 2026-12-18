import { useEffect } from "react";
import type { RoomAgent } from "./roomMembers";

const listeners = new Map<string, Set<() => void>>();
const handOffListeners = new Map<string, Set<(agent: RoomAgent) => void>>();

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

/** Open the hand-off dialog for *agent*, e.g. the composer's "Switch agent…". */
export function requestHandOffRoomAgent(room: string, agent: RoomAgent): void {
  handOffListeners.get(room)?.forEach((open) => open(agent));
}

/** Answer {@link requestHandOffRoomAgent} for this room while mounted; *open* must be stable. */
export function useHandOffRoomAgentRequests(room: string, open: (agent: RoomAgent) => void): void {
  useEffect(() => {
    const forRoom = handOffListeners.get(room) ?? new Set();
    handOffListeners.set(room, forRoom.add(open));
    return () => {
      forRoom.delete(open);
      if (forRoom.size === 0) handOffListeners.delete(room);
    };
  }, [room, open]);
}
