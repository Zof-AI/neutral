import { useMemo, useState } from "react";
import { Message, MessageContent } from "@/components/ai-elements/message";
import { useThirdEyeAdmin } from "@/hooks/useZofThirdEyeVariant";
import type { AnyBlock } from "@/lib/blocks";
import {
  dismissThirdEyeNudge,
  firstFileChangeIsLatestTurn,
  isThirdEyeNudgeDismissed,
  thirdEyeVariant,
  withThirdEyeInvites,
} from "@/lib/zofThirdEye";
import {
  collapseThirdEyeInvite,
  sendThirdEyeInviteToAgent,
  type ThirdEyeInvite,
  useZofThirdEyeStore,
} from "@/store/zofThirdEyeStore";
import { ThirdEyeInviteCard } from "./ThirdEyeInviteCard";
import { ThirdEyeNudge } from "./ThirdEyeNudge";

const NO_INVITES: ThirdEyeInvite[] = [];

/** The transcript's blocks with this tab's unsent @Zof invites placed where they were sent. */
export function useThirdEyeBlocks(blocks: AnyBlock[], conversationId: string | null): AnyBlock[] {
  const invites = useZofThirdEyeStore((s) =>
    conversationId ? (s.invites[conversationId] ?? NO_INVITES) : NO_INVITES,
  );
  return useMemo(
    () => withThirdEyeInvites(blocks, conversationId, invites),
    [blocks, conversationId, invites],
  );
}

/** One unsent @Zof message and the card Neutral answered with in Zof's place. */
export function ThirdEyeInviteBubble({
  sessionId,
  inviteId,
}: {
  sessionId: string;
  inviteId: string;
}) {
  const invite = useZofThirdEyeStore((s) => s.invites[sessionId]?.find((i) => i.id === inviteId));
  const isAdmin = useThirdEyeAdmin();
  if (!invite) return null;
  return (
    <div className="flex flex-col gap-4">
      {/* Picked from the "@" menu: nothing was sent, and the draft stays in the composer. */}
      {invite.text && (
        <Message from="user">
          <MessageContent className="whitespace-pre-wrap">{invite.text}</MessageContent>
        </Message>
      )}
      <ThirdEyeInviteCard
        variant={thirdEyeVariant(invite.situation, isAdmin)}
        collapsed={invite.collapsed}
        onNotNow={() => collapseThirdEyeInvite(sessionId, inviteId)}
        onSendAnyway={
          invite.text ? () => sendThirdEyeInviteToAgent(sessionId, inviteId) : undefined
        }
      />
    </div>
  );
}

/** The once-per-room nudge under the first agent reply that changed files. */
export function ZofThirdEyeRoom({
  conversationId,
  blocks,
  showsWorking,
}: {
  conversationId: string | null;
  blocks: readonly AnyBlock[];
  showsWorking: boolean;
}) {
  const [dismissedRoom, setDismissedRoom] = useState<string | null>(null);
  const showNudge =
    !!conversationId &&
    !showsWorking &&
    dismissedRoom !== conversationId &&
    firstFileChangeIsLatestTurn(blocks) &&
    !isThirdEyeNudgeDismissed(conversationId);
  if (!showNudge) return null;
  return (
    <ThirdEyeNudge
      onDismiss={() => {
        dismissThirdEyeNudge(conversationId);
        setDismissedRoom(conversationId);
      }}
    />
  );
}
