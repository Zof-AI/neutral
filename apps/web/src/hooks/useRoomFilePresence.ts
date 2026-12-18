import { useCallback, useMemo } from "react";
import type { FileTreeProps } from "@/components/file-tree/vendored";
import { useRoomChanges } from "@/lib/roomChanges";
import { useRoomMembers } from "@/lib/roomMembers";
import { presenceDecoration, roomPresence } from "@/lib/roomPresence";
import { useRoomHasAgentCopies } from "./useRoomHasAgentCopies";

/** Marks for the Files tree rooted at `treeRoot` saying which agent is changing what, in a room. */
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
    (row) => presenceDecoration(presence, row),
    [presence],
  );
  return presence.files.size > 0 ? decorate : undefined;
}
