import { useEffect, useState, useSyncExternalStore } from "react";
import { CheckIcon, ClockIcon, FileTextIcon, XIcon } from "lucide-react";
import { MOBILE_CHOICE_CLASS } from "@/components/blocks/mobileChoiceClasses";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import type { RoomRequest, RoomRequestDecision } from "@/lib/roomRequestItems";
import { useRoomMembersState } from "@/lib/roomMembers";
import { decideRoomRequest } from "@/lib/roomRequests";
import { recordRoomRequestDecision, useRoomRequestDecision } from "@/store/roomRequestStore";

const EXPIRED = "Expired after 24 hours";
const ROOMS_OFF = "Rooms are turned off on this server, so this request expired.";
const ROOMS_WERE_OFF =
  "Rooms were turned off on this server, so this request expired. " +
  "Once they are on, ask for a new one.";
// Longer waits overflow setTimeout and would fire at once.
const MAX_TIMER_MS = 2 ** 31 - 1;

/** Whether the request's time has run out, updated when it does. */
function useExpired(expiresAt: number): boolean {
  const [now, setNow] = useState(() => Date.now());
  const left = expiresAt - now;
  useEffect(() => {
    if (left <= 0) return;
    const timer = setTimeout(() => setNow(Date.now()), Math.min(left, MAX_TIMER_MS));
    return () => clearTimeout(timer);
  }, [left]);
  return left <= 0;
}

function outcome(request: RoomRequest, decision: RoomRequestDecision | null): string {
  switch (decision?.status) {
    case "approved":
      return `Approved by ${request.adderName}`;
    case "declined":
      return `Declined by ${request.adderName}`;
    case "void":
      return decision.reason ?? "This request can't run anymore.";
    case "expired":
      return decision.reason ?? EXPIRED;
    default:
      return EXPIRED;
  }
}

/**
 * A teammate's message to someone else's agent. Only the person who added the agent gets
 * Approve and Decline; everyone else sees who it waits for, and later how it ended.
 */
export function RoomRequestCard({ request }: { request: RoomRequest }) {
  const room = useScopedConversationId();
  const viewer = useSyncExternalStore(subscribeIdentity, getCurrentUserId);
  const info = useServerInfo();
  // Until the server has said, the card shows as usual; the server refuses an answer anyway.
  const roomsOn = info === "loading" || isFeatureEnabled(info, "room_collaboration");
  const decision = useRoomRequestDecision(request.id);
  const expired = useExpired(request.expiresAt);
  const { members } = useRoomMembersState(room);
  const cutoff = members?.requestsExpiredBefore;
  // The server expires it the same way; an unreadable time counts as before the switch.
  const switchedOff = !decision && cutoff != null && !(request.createdAt >= cutoff);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const off = !decision && !roomsOn;
  const open = !decision && !expired && !off && !switchedOff;
  const mine = viewer !== null && viewer === request.adder;

  const decide = async (choice: "approve" | "decline") => {
    if (!room) return;
    setBusy(true);
    setError(null);
    try {
      const status = await decideRoomRequest(room, request, choice);
      // Everyone else hears it from the room; this page may have missed that event.
      recordRoomRequestDecision({ id: request.id, status, reason: null });
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : "Couldn't send. Try again.");
      setBusy(false);
    }
  };

  return (
    <Alert data-testid="room-request" className="max-w-2xl">
      <ClockIcon className="size-4" aria-hidden />
      <AlertTitle className="break-words whitespace-normal">
        {request.fromName} asked {request.agentName}
      </AlertTitle>
      <AlertDescription className="flex min-w-0 flex-col gap-2">
        {request.text && (
          <p className="break-words whitespace-pre-wrap text-foreground">{request.text}</p>
        )}
        {request.files.length > 0 && (
          <p className="flex min-w-0 items-start gap-1 text-sm">
            <FileTextIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden />
            <span className="sr-only">Attached files:</span>
            <span className="min-w-0 break-all">{request.files.join(", ")}</span>
          </p>
        )}
        {open && mine && (
          <>
            <p className="text-sm">Runs on your computer and account.</p>
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                size="sm"
                className={MOBILE_CHOICE_CLASS}
                disabled={busy}
                onClick={() => void decide("approve")}
              >
                <CheckIcon className="mr-1 size-3.5" aria-hidden />
                Approve
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className={MOBILE_CHOICE_CLASS}
                disabled={busy}
                onClick={() => void decide("decline")}
              >
                <XIcon className="mr-1 size-3.5" aria-hidden />
                Decline
              </Button>
            </div>
          </>
        )}
        <p role="status" className="text-sm">
          {off ? ROOMS_OFF : switchedOff ? ROOMS_WERE_OFF : !open && outcome(request, decision)}
          {open && !mine && `Waiting for ${request.adderName} to approve`}
          {open && mine && busy && "Sending…"}
        </p>
        {open && error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </AlertDescription>
    </Alert>
  );
}
