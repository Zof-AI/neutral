import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useRoomMembers } from "@/lib/roomMembers";

/** Whether agents work in their own copies in this room, so its work shows by author. */
export function useRoomHasAgentCopies(sessionId: string | null | undefined): boolean {
  const enabled = isFeatureEnabled(useServerInfo(), "room_collaboration");
  const members = useRoomMembers(enabled ? sessionId : null);
  return members?.agents.some((agent) => !agent.isDefault) ?? false;
}
