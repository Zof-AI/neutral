import { useEffect, useState } from "react";
import { CheckIcon, GitMergeIcon, Loader2Icon, XIcon } from "lucide-react";
import { RoomLandConfirmDialog } from "@/components/RoomLandConfirmDialog";
import { Button } from "@/components/ui/button";
import { useZofMentionInvite } from "@/hooks/useZofThirdEyeVariant";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  landRoom,
  previewRoomLand,
  type RoomLandPreview,
  type RoomLandRun,
  useRoomMembers,
} from "@/lib/roomMembers";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { useRoomLandEnd } from "@/store/roomLandStore";

type LandState =
  | { kind: "idle" }
  | { kind: "starting" }
  /** The person OKs the commit message, and the work itself where Zof won't check it. */
  | { kind: "confirm"; preview: RoomLandPreview }
  /** Waiting for this run's end event, matched on its id and start. */
  | { kind: "running"; run: RoomLandRun; doing: string }
  /** Past the wait: the button works again, but a late end still resolves this run. */
  | { kind: "stale"; run: RoomLandRun }
  /** Something to say that isn't a failure, e.g. a run this page can't follow. */
  | { kind: "notice"; sentence: string }
  | { kind: "landed"; sentence: string; checked: boolean }
  | { kind: "failed"; sentence: string };

// A run that never sends its end (e.g. the server restarted) mustn't lock the button.
const LAND_TIMEOUT_MS = 25 * 60 * 1000;
const ZOF_CHECKS = "Zof is checking the combined work…";
const LANDING = "Landing the agents' work…";
const STILL_CHECKING = "Still checking? Reload to see the result.";
const UNNAMED_RUN = "Land started, but this page can't follow it. Reload to see the result.";
// Outcomes are also posted in the room, so the banner gets out of the way on its own.
const OUTCOME_MS = 8_000;
const FAILURE_MS = 15_000;

function startError(err: unknown): string {
  if (err instanceof ApiError) return err.message || "Land couldn't start. Try again.";
  return "Couldn't reach the server. Try again.";
}

/**
 * Land beside the room's members, for its owner and managers: Zof checks the agents'
 * combined work, then it lands in the room's folder. Without Zof, only conflicts are checked
 * and the person confirms what lands first.
 */
export function RoomLandButton({ sessionId }: { sessionId: string }) {
  const enabled = isFeatureEnabled(useServerInfo(), "room_collaboration");
  const members = useRoomMembers(enabled ? sessionId : null);
  const { situation, openInvite } = useZofMentionInvite(enabled ? sessionId : null);
  // Tagged with its room: the header stays mounted when the viewer switches rooms.
  const [tagged, setTagged] = useState<{ room: string; state: LandState }>({
    room: sessionId,
    state: { kind: "idle" },
  });
  const state: LandState = tagged.room === sessionId ? tagged.state : { kind: "idle" };
  const setState = (next: LandState) => setTagged({ room: sessionId, state: next });
  const running = state.kind === "running" || state.kind === "stale" ? state.run : null;
  const end = useRoomLandEnd(sessionId, running);
  const shown: LandState = end
    ? end.outcome === "landed"
      ? { kind: "landed", sentence: end.sentence, checked: end.checked === true }
      : { kind: "failed", sentence: end.sentence }
    : state;

  const waiting = shown.kind === "running" ? shown.run : null;
  useEffect(() => {
    if (!waiting) return;
    const room = sessionId;
    const timer = setTimeout(
      () => setTagged({ room, state: { kind: "stale", run: waiting } }),
      LAND_TIMEOUT_MS,
    );
    return () => clearTimeout(timer);
  }, [sessionId, waiting]);

  const settled =
    shown.kind === "landed" || shown.kind === "notice" || shown.kind === "failed" ? shown : null;
  const settledKind = settled?.kind;
  const settledSentence = settled?.sentence;
  useEffect(() => {
    if (!settledKind) return;
    const room = sessionId;
    const timer = setTimeout(
      () => setTagged({ room, state: { kind: "idle" } }),
      settledKind === "failed" ? FAILURE_MS : OUTCOME_MS,
    );
    return () => clearTimeout(timer);
  }, [sessionId, settledKind, settledSentence]);

  if (!enabled || !members?.canManage) return null;
  if (!members.agents.some((agent) => !agent.isDefault)) return null;

  const busy = shown.kind === "starting" || shown.kind === "running";
  // Outcomes are full sentences; the header has no room for them, so they drop below as a banner.
  const banner =
    shown.kind === "landed" ||
    shown.kind === "failed" ||
    shown.kind === "notice" ||
    shown.kind === "stale";
  const start = async (doing: string, confirm?: string, message?: string) => {
    const run = await landRoom(sessionId, confirm, message);
    setState(run ? { kind: "running", run, doing } : { kind: "notice", sentence: UNNAMED_RUN });
  };
  const attempt = async (step: () => Promise<void>) => {
    setState({ kind: "starting" });
    try {
      await step();
    } catch (err) {
      setState({ kind: "failed", sentence: startError(err) });
    }
  };
  const land = () =>
    attempt(async () => {
      const found = await previewRoomLand(sessionId);
      if (typeof found === "object") setState({ kind: "confirm", preview: found });
      else await start(found === "running" ? LANDING : ZOF_CHECKS);
    });

  return (
    // Never shrinks: in a narrow header the members summary and title give way, not Land.
    <div className="relative flex shrink-0 items-center gap-1.5" data-testid="room-land">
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
      <div
        className={cn(
          "items-start gap-1.5",
          banner
            ? "absolute top-full right-0 z-30 mt-2 flex w-max max-w-[min(24rem,calc(100vw-2rem))] rounded-lg border bg-card px-3 py-2 shadow-md"
            : "flex max-w-48 min-w-0 max-@[44rem]/chat-header:sr-only",
        )}
      >
        <span
          role="status"
          aria-live="polite"
          aria-busy={busy}
          data-testid="room-land-status"
          data-layout={banner ? "banner" : "inline"}
          className={cn(
            "flex min-w-0 items-center gap-1 text-sm",
            banner ? "break-words" : "truncate whitespace-nowrap",
            shown.kind === "failed" ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {shown.kind === "starting" && "Checking what can land…"}
          {shown.kind === "running" && shown.doing}
          {shown.kind === "landed" && (
            <>
              {shown.checked && (
                <CheckIcon className="size-3.5 shrink-0 text-foreground" aria-hidden />
              )}
              <span className="text-foreground">{shown.sentence}</span>
            </>
          )}
          {shown.kind === "stale" && STILL_CHECKING}
          {(shown.kind === "failed" || shown.kind === "notice") && shown.sentence}
        </span>
        {banner && (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Dismiss"
            onClick={() => setState({ kind: "idle" })}
            className="-my-0.5 -mr-1 shrink-0 text-muted-foreground hover:text-foreground"
          >
            <XIcon className="size-3.5" aria-hidden />
          </Button>
        )}
      </div>
      <RoomLandConfirmDialog
        preview={shown.kind === "confirm" ? shown.preview : null}
        onLand={(preview, message) =>
          void attempt(() =>
            preview.confirm
              ? start(LANDING, preview.confirm, message)
              : start(ZOF_CHECKS, undefined, message),
          )
        }
        onCancel={() => setState({ kind: "idle" })}
        // Zof can answer here without checking Land, so there is nothing to connect.
        onConnectZof={
          members.zof
            ? undefined
            : () => {
                setState({ kind: "idle" });
                openInvite(situation ?? "server");
              }
        }
      />
    </div>
  );
}
