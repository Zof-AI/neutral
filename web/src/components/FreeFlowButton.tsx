import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { CheckIcon, SquareIcon, WorkflowIcon } from "lucide-react";
import { RoomAgentMark } from "@/components/RoomAgentMark";
import { Button } from "@/components/ui/button";
import { COMPOSER_COLLAPSED_LABEL_CLASS } from "@/components/composer/ChatComposer";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { roomMembersKey, startFreeFlow, stopFreeFlow, useRoomMembers } from "@/lib/roomMembers";

const FLASH_MS = 1200;

/** Three dots that bounce in turn; still under reduced motion. */
function WorkingDots() {
  return (
    <span aria-hidden className="flex items-center gap-[3px]">
      {[0, 150, 300].map((delay) => (
        <span
          key={delay}
          style={{ animationDelay: `${delay}ms` }}
          className="size-1 rounded-full bg-muted-foreground animate-free-flow-dot motion-reduce:animate-none"
        />
      ))}
    </span>
  );
}

/**
 * Composer chip that starts and stops a Free Flow run: one goal for the room's
 * agents. Shows the turn count while it runs and briefly flashes how it ended.
 * Renders nothing when the session is not a shared room, or rooms are off.
 */
export function FreeFlowButton({ sessionId }: { sessionId: string | null }) {
  const members = useRoomMembers(sessionId);
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [goal, setGoal] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [flash, setFlash] = useState<"Done" | "Stopped" | null>(null);

  const flow = members?.freeFlow?.state === "running" ? members.freeFlow : null;
  const endedAs = members?.freeFlow?.state === "stopped" ? "Stopped" : "Done";
  const wasRunning = useRef(false);
  const openRef = useRef(open);
  openRef.current = open;

  // Per-room state starts clean when the room changes.
  const [seenSession, setSeenSession] = useState(sessionId);
  if (seenSession !== sessionId) {
    setSeenSession(sessionId);
    setOpen(false);
    setGoal("");
    setError(null);
    setBusy(false);
    setStopping(false);
    setFlash(null);
    wasRunning.current = false;
  }

  useEffect(() => {
    if (flow) {
      wasRunning.current = true;
      return;
    }
    if (!wasRunning.current || !members) return;
    wasRunning.current = false;
    if (stopping) {
      setStopping(false);
      setOpen(false);
    }
    if (!openRef.current || stopping) setFlash(endedAs);
  }, [flow, members, stopping, endedAs]);

  useEffect(() => {
    if (!flash) return;
    const timer = setTimeout(() => setFlash(null), FLASH_MS);
    return () => clearTimeout(timer);
  }, [flash]);

  // Rooms off: the server offers no agents to add, and Free Flow is off with them.
  if (!members || members.addable.length === 0) return null;
  const turn = flow ? Math.min(flow.turn + 1, flow.max) : 0;

  const run = async (action: () => Promise<unknown>, closeOnDone = true) => {
    setBusy(true);
    setError(null);
    try {
      await action();
      if (closeOnDone) setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
      await queryClient.invalidateQueries({ queryKey: roomMembersKey(sessionId ?? "") });
    }
  };
  const start = () => {
    const text = goal.trim();
    if (!text || busy || !sessionId) return;
    void run(async () => {
      await startFreeFlow(sessionId ?? "", text);
      setGoal("");
    });
  };

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setError(null);
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          data-testid="free-flow-trigger"
          aria-label={flow ? `Free Flow, turn ${turn} of ${flow.max}` : (flash ?? "Free Flow")}
          className={cn(
            "flex h-8 mobile-touch-target mobile-app:h-auto min-w-0 w-auto shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded-lg bg-transparent px-2 text-foreground transition-colors duration-200 hover:bg-muted/70 dark:hover:bg-muted/50 md:h-7",
            flow && "bg-emerald-500/10 text-emerald-700 dark:text-emerald-300",
          )}
        >
          {flow ? (
            <>
              <span
                aria-hidden
                className="size-2 shrink-0 rounded-full bg-emerald-500 animate-free-flow-pulse motion-reduce:animate-none"
              />
              <span
                className={cn(
                  "min-w-0 truncate text-ui font-normal",
                  COMPOSER_COLLAPSED_LABEL_CLASS,
                )}
              >
                Turn {turn} of {flow.max}
              </span>
            </>
          ) : (
            <>
              {flash === "Done" ? (
                <CheckIcon className="size-3 shrink-0" aria-hidden />
              ) : flash === "Stopped" ? (
                <SquareIcon className="size-3 shrink-0" aria-hidden />
              ) : (
                <WorkflowIcon className="size-3 shrink-0" aria-hidden />
              )}
              <span
                key={flash ?? "idle"}
                className={cn(
                  "min-w-0 truncate text-ui font-normal",
                  flash && "animate-free-flow-label-enter motion-reduce:animate-none",
                  COMPOSER_COLLAPSED_LABEL_CLASS,
                )}
              >
                {flash ?? "Free Flow"}
              </span>
            </>
          )}
        </button>
      </PopoverTrigger>
      <PopoverContent
        side="top"
        align="start"
        data-testid="free-flow-panel"
        className="menu-surface w-80 max-w-[calc(100vw-2rem)] flex flex-col gap-2 rounded-[12px] p-3 ring-0"
      >
        {flow ? (
          <>
            <div className="text-ui font-medium text-foreground">Free Flow is running</div>
            <div className="h-1 overflow-hidden rounded-full bg-muted">
              <div
                role="progressbar"
                aria-label="Free Flow progress"
                aria-valuemin={0}
                aria-valuemax={flow.max}
                aria-valuenow={turn}
                style={{ width: `${flow.max > 0 ? (turn / flow.max) * 100 : 0}%` }}
                className="h-full rounded-full bg-emerald-500 transition-[width] duration-200 ease-[cubic-bezier(0.2,0,0,1)] motion-reduce:transition-none"
              />
            </div>
            <ul className="flex flex-col gap-1">
              {members.agents.map((agent) => (
                <li key={agent.key} className="flex items-center gap-2 text-ui text-foreground">
                  <RoomAgentMark harness={agent.harness} className="size-4" />
                  <span className="min-w-0 flex-1 truncate">{agent.name}</span>
                  {agent.status === "working" && <WorkingDots />}
                </li>
              ))}
            </ul>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={busy || stopping}
              onClick={() => {
                if (!sessionId) return;
                setStopping(true);
                void run(async () => {
                  try {
                    await stopFreeFlow(sessionId);
                  } catch (err) {
                    setStopping(false);
                    throw err;
                  }
                }, false);
              }}
            >
              {stopping ? "Stopping…" : "Stop"}
            </Button>
          </>
        ) : (
          <>
            <div className="text-ui font-medium text-foreground">Free Flow</div>
            <p className="text-sm text-muted-foreground">
              Give the agents one goal. They'll plan, split the work and hand over to each other.
              Zof checks the result.
            </p>
            <Textarea
              aria-label="Free Flow goal"
              placeholder="What should the agents get done?"
              maxLength={2000}
              value={goal}
              onChange={(event) => setGoal(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
                  event.preventDefault();
                  start();
                }
              }}
              className="min-h-16"
            />
            <Button type="button" size="sm" disabled={busy || goal.trim() === ""} onClick={start}>
              Go
            </Button>
          </>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}
