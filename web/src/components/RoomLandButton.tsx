import { useState } from "react";
import { CheckIcon, GitMergeIcon, Loader2Icon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useZofMentionInvite } from "@/hooks/useZofThirdEyeVariant";
import type { AnyBlock } from "@/lib/blocks";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { landRoom, useRoomMembers } from "@/lib/roomMembers";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";

type LandState =
  | { kind: "idle" }
  | { kind: "starting" }
  /** Waiting for Zof's answer: replies already in the room when Land was pressed don't count. */
  | { kind: "running"; seen: ReadonlySet<string> }
  | { kind: "landed" }
  | { kind: "failed"; sentence: string };

// Zof's direct posts carry this response id prefix (`DIRECT_RESPONSE_PREFIX` on the server).
const ZOF_POST = "zof_speaker_";
// The server's landed sentence: "{name} landed {agents}' work after Zof's check."
const LANDED = / landed .+ work after Zof's check\.$/;
const NO_BLOCKS: readonly AnyBlock[] = [];

/** Zof's answer to a Land in *blocks* that wasn't in the room before, if it has come. */
function landOutcome(
  blocks: readonly AnyBlock[],
  seen: ReadonlySet<string>,
): Extract<LandState, { kind: "landed" | "failed" }> | null {
  for (const block of blocks) {
    if (block.type !== "text_done" || !block.ctx.responseId.startsWith(ZOF_POST)) continue;
    if (seen.has(block.ctx.responseId)) continue;
    const text = block.fullText.trim();
    if (LANDED.test(text)) return { kind: "landed" };
    // Every refusal after the check starts this way; Zof's other check messages don't.
    if (text.startsWith("Land ")) return { kind: "failed", sentence: text };
  }
  return null;
}

// The server's 409 when a Land is already running, e.g. one started before a reload.
const ALREADY_RUNNING = "Land is already running in this room.";

function startError(err: unknown): string {
  if (err instanceof ApiError) return err.message || "Land couldn't start. Try again.";
  return "Couldn't reach the server. Try again.";
}

/**
 * Land beside the room's members, for its owner and managers: Zof checks the agents'
 * combined work, then it lands in the room's folder. Without Zof it opens Zof's invite.
 */
export function RoomLandButton({ sessionId }: { sessionId: string }) {
  const enabled = isFeatureEnabled(useServerInfo(), "room_collaboration");
  const members = useRoomMembers(enabled ? sessionId : null);
  const { situation, openInvite } = useZofMentionInvite(enabled ? sessionId : null);
  const blocks = useChatStore((s) => (s.conversationId === sessionId ? s.blocks : NO_BLOCKS));
  // Tagged with its room: the header stays mounted when the viewer switches rooms.
  const [tagged, setTagged] = useState<{ room: string; state: LandState }>({
    room: sessionId,
    state: { kind: "idle" },
  });
  const state: LandState = tagged.room === sessionId ? tagged.state : { kind: "idle" };
  const setState = (next: LandState) => setTagged({ room: sessionId, state: next });

  // Read from the room's messages on each render, so Zof's answer ends the run without an effect.
  const shown = state.kind === "running" ? (landOutcome(blocks, state.seen) ?? state) : state;

  if (!enabled || !members?.canManage) return null;
  if (!members.agents.some((agent) => !agent.isDefault)) return null;

  const busy = shown.kind === "starting" || shown.kind === "running";
  const land = async () => {
    if (!members.zof) {
      openInvite(situation ?? "server");
      return;
    }
    const seen = new Set(blocks.map((block) => block.ctx.responseId));
    setState({ kind: "starting" });
    try {
      await landRoom(sessionId);
      setState({ kind: "running", seen });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.message === ALREADY_RUNNING) {
        setState({ kind: "running", seen });
        return;
      }
      setState({ kind: "failed", sentence: startError(err) });
    }
  };

  return (
    <div className="flex min-w-0 shrink items-center gap-1.5" data-testid="room-land">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        disabled={busy}
        onClick={() => void land()}
        className="shrink-0 gap-1.5 px-1.5 text-sm text-muted-foreground hover:text-foreground"
      >
        {busy ? (
          <Loader2Icon className="size-3.5 animate-spin" aria-hidden />
        ) : (
          <GitMergeIcon className="size-3.5" aria-hidden />
        )}
        Land
      </Button>
      <span
        role="status"
        aria-live="polite"
        aria-busy={busy}
        data-testid="room-land-status"
        className={cn(
          "flex min-w-0 max-w-md items-center gap-1 text-sm break-words whitespace-normal",
          shown.kind === "failed" ? "text-destructive" : "text-muted-foreground",
        )}
      >
        {shown.kind === "running" && "Zof is checking the combined work…"}
        {shown.kind === "landed" && (
          <>
            <CheckIcon className="size-3.5 shrink-0 text-foreground" aria-hidden />
            <span className="text-foreground">Landed after Zof&apos;s check.</span>
          </>
        )}
        {shown.kind === "failed" && shown.sentence}
      </span>
    </div>
  );
}
