import { useCallback, useMemo } from "react";
import type { FileTreeProps } from "@/components/file-tree/vendored";
import { useRoomChanges } from "@/lib/roomChanges";
import { useRoomMembers } from "@/lib/roomMembers";
import { roomPresence, roomRowDecoration } from "@/lib/roomPresence";
import { useRoomHasAgentCopies } from "./useRoomHasAgentCopies";

/**
 * Marks for the Files tree rooted at `treeRoot` in a room: which agent is changing what, and
 * which secret-looking files the agents never get, so a room on your own folder doesn't look
 * like it shares them.
 */
export function useRoomFilePresence(
  sessionId: string,
  treeRoot: string | null,
  active: boolean,
): FileTreeProps["renderRowDecoration"] {
  const room = useRoomHasAgentCopies(sessionId);
  const members = useRoomMembers(room ? sessionId : null);
  const working = members?.agents.some((agent) => agent.status === "working") ?? false;
  const { data } = useRoomChanges(sessionId, { enabled: room && active, working });
  const folder = members?.folder ?? null;
  const presence = useMemo(() => roomPresence(data, folder, treeRoot), [data, folder, treeRoot]);
  const decorate = useCallback<NonNullable<FileTreeProps["renderRowDecoration"]>>(
    (row) => roomRowDecoration(presence, row),
    [presence],
  );
  return room ? decorate : undefined;
}
