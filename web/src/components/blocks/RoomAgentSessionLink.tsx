import { useChatStore } from "@/store/chatStore";
import type { RoomReplyAgent } from "@/lib/conversationItems";
import { useRoomMembers } from "@/lib/roomMembers";
import { Link } from "@/lib/routing";

/** Opens the failed agent's own session, for the one person the server lets in. */
export function RoomAgentSessionLink({ agent }: { agent: RoomReplyAgent }) {
  const members = useRoomMembers(useChatStore((state) => state.conversationId));
  const sessionId = members?.agents.find((member) => member.key === agent.key)?.sessionId;
  if (!sessionId) return null;
  return (
    <Link
      to={`/c/${encodeURIComponent(sessionId)}`}
      className="mt-1 inline-block text-sm text-foreground underline underline-offset-2"
    >
      Open {agent.name}&apos;s session
    </Link>
  );
}
