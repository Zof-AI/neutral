import { useState } from "react";
import { ChevronDownIcon, SquareIcon } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { RoomAgentMark, RoomPersonAvatar, RoomTypingIndicator } from "@/components/RoomMembers";
import { Button } from "@/components/ui/button";
import { useNow } from "@/hooks/useNow";
import { useRoomHasAgentCopies } from "@/hooks/useRoomHasAgentCopies";
import { roomAgentsAwaitingApproval } from "@/lib/blocks";
import { getCurrentAuthorId } from "@/lib/identity";
import { shortAgentName } from "@/lib/roomChanges";
import {
  type RoomAgent,
  roomMembersKey,
  stopAllRoomAgents,
  stopRoomAgent,
  useRoomMembers,
} from "@/lib/roomMembers";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";

const agents = (count: number) => `${count} ${count === 1 ? "agent" : "agents"}`;
const waiting = (count: number) => `${count} ${count === 1 ? "message" : "messages"} waiting`;

/**
 * What the strip says in one line: "2 agents working · 1 message waiting". *asking* holds the
 * keys of agents whose approval card this viewer can see; those wait for approval.
 */
export function lanesSummary(
  list: readonly RoomAgent[],
  asking: ReadonlySet<string> = new Set(),
): string {
  const working = list.filter(
    (agent) => agent.status === "working" && !asking.has(agent.key),
  ).length;
  const approving = list.filter((agent) => asking.has(agent.key)).length;
  const queued = list.reduce((total, agent) => total + (agent.waiting ?? 0), 0);
  return [
    ...(working > 0 ? [`${agents(working)} working`] : []),
    ...(approving > 0 ? [`${agents(approving)} waiting for approval`] : []),
    ...(working + approving === 0 ? ["No agent is working"] : []),
    ...(queued > 0 ? [waiting(queued)] : []),
  ].join(" · ");
}

/**
 * Everyone in a room above the composer: what each agent is doing now, for how long and how
 * many messages wait for it, with Stop. Working agents always show; the rest on demand.
 */
export function RoomLanes({ sessionId }: { sessionId: string | null }) {
  const room = useRoomHasAgentCopies(sessionId);
  if (!sessionId || !room) return <RoomTypingIndicator sessionId={sessionId} />;
  return <Lanes key={sessionId} room={sessionId} />;
}

function Lanes({ room }: { room: string }) {
  const members = useRoomMembers(room);
  const viewers = useChatStore((state) => state.viewers);
  // Joined to a string so the selector's result is stable between renders.
  const askingKeys = useChatStore((state) =>
    state.conversationId === room ? roomAgentsAwaitingApproval(state.blocks).join("\n") : "",
  );
  const asking = new Set(askingKeys ? askingKeys.split("\n") : []);
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [stopping, setStopping] = useState<readonly string[]>([]);
  const [error, setError] = useState<string | null>(null);
  if (!members) return null;

  const busy = members.agents.filter(
    (agent) => agent.status === "working" || asking.has(agent.key) || (agent.waiting ?? 0) > 0,
  );
  const stoppable = busy.filter((agent) => agent.status === "working" && agent.stoppable);
  const stop = async (keys: string[], action: () => Promise<unknown>) => {
    setStopping((current) => [...current, ...keys]);
    setError(null);
    try {
      await action();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setStopping((current) => current.filter((key) => !keys.includes(key)));
      void client.invalidateQueries({ queryKey: roomMembersKey(room) });
    }
  };
  const shown = open ? members.agents : busy;
  const self = getCurrentAuthorId();
  const here = new Map(viewers.map((viewer) => [viewer.userId, viewer.idle]));
  return (
    <section
      aria-label="Who's doing what"
      data-testid="room-lanes"
      className="mx-3 mb-1 rounded-lg border border-border bg-background text-sm"
    >
      <div className="flex items-center gap-1 pr-1">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className="mobile-touch-target flex min-w-0 flex-1 items-center gap-1.5 rounded-lg px-2.5 py-1 text-left text-muted-foreground hover:text-foreground"
        >
          <ChevronDownIcon
            aria-hidden
            className={cn("size-3.5 shrink-0 transition-transform", !open && "-rotate-90")}
          />
          <span role="status" className="truncate">
            {lanesSummary(members.agents, asking)}
          </span>
        </button>
        {stoppable.length > 1 && members.canStopAll && (
          <StopButton
            label="Stop all"
            name="Stop every agent"
            busy={stoppable.every((agent) => stopping.includes(agent.key))}
            onClick={() =>
              void stop(
                stoppable.map((agent) => agent.key),
                () => stopAllRoomAgents(room, members.agents),
              )
            }
          />
        )}
      </div>
      {(shown.length > 0 || open) && (
        <ul className="max-h-40 overflow-y-auto border-t border-border px-2.5 py-1">
          {open &&
            members.people.map((person) => (
              <li key={`person:${person.id}`} className="flex min-h-7 items-center gap-2">
                <RoomPersonAvatar id={person.id} name={person.name} />
                <span className="min-w-0 flex-1 truncate">{person.name}</span>
                <span className="shrink-0 text-muted-foreground">
                  {person.id === self
                    ? "You"
                    : !here.has(person.id)
                      ? "Not here"
                      : here.get(person.id)
                        ? "Away"
                        : "Here"}
                </span>
              </li>
            ))}
          {shown.map((agent) => (
            <Lane
              key={agent.key}
              agent={agent}
              asking={asking.has(agent.key)}
              stopping={stopping.includes(agent.key)}
              onStop={() => void stop([agent.key], () => stopRoomAgent(room, agent.key))}
            />
          ))}
        </ul>
      )}
      {error && (
        <p role="alert" className="border-t border-border px-2.5 py-1 text-destructive">
          {error}
        </p>
      )}
    </section>
  );
}

function Lane({
  agent,
  asking,
  stopping,
  onStop,
}: {
  agent: RoomAgent;
  asking: boolean;
  stopping: boolean;
  onStop: () => void;
}) {
  const working = agent.status === "working";
  const doing = asking
    ? "waiting for approval"
    : working
      ? (agent.activity ?? "working")
      : agent.handedOff
        ? "handed its work on"
        : agent.status === "offline"
          ? "not started"
          : "idle";
  return (
    <li className="flex min-h-7 items-center gap-2" data-testid="room-lane">
      <RoomAgentMark harness={agent.harness} className="size-4 shrink-0" />
      <span
        className="min-w-0 flex-1 truncate"
        title={`${agent.name}${agent.addedByName ? `, added by ${agent.addedByName}` : ""}: ${doing}`}
      >
        {shortAgentName(agent.name)} <span className="text-muted-foreground">{doing}</span>
      </span>
      {(agent.waiting ?? 0) > 0 && (
        <span className="shrink-0 text-muted-foreground">{waiting(agent.waiting ?? 0)}</span>
      )}
      {working && agent.startedAt != null && <Elapsed since={agent.startedAt} />}
      {working && agent.stoppable && (
        <StopButton label="Stop" name={`Stop ${agent.name}`} busy={stopping} onClick={onStop} />
      )}
    </li>
  );
}

/** Whole minutes: the shared clock ticks every half minute. */
function Elapsed({ since }: { since: number }) {
  const minutes = Math.floor((useNow().getTime() / 1000 - since) / 60);
  return (
    <span className="shrink-0 text-muted-foreground tabular-nums">
      {minutes < 1 ? "just now" : `${minutes.toLocaleString()}m`}
    </span>
  );
}

function StopButton({
  label,
  name,
  busy,
  onClick,
}: {
  label: string;
  name: string;
  busy: boolean;
  onClick: () => void;
}) {
  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      disabled={busy}
      aria-label={name}
      onClick={onClick}
      className="mobile-touch-target h-6 shrink-0 gap-1 px-1.5 text-sm text-muted-foreground hover:text-foreground"
    >
      <SquareIcon aria-hidden className="size-3 fill-current" />
      {busy ? "Stopping…" : label}
    </Button>
  );
}
