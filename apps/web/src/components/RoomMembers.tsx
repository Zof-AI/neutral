import { useCallback, useState } from "react";
import { createPortal } from "react-dom";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowRightLeftIcon, FileDiffIcon, PlusIcon, UsersIcon } from "lucide-react";
import { RoomLandButton } from "@/components/RoomLandButton";
import { RoomWorkDialog } from "@/components/RoomWorkDialog";
import { AvatarStack, type AvatarStackItem } from "@/components/PresenceAvatars";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Switch } from "@/components/ui/switch";
import { RoomAgentMark } from "@/components/RoomAgentMark";
import { RoomBringInDialog } from "@/components/RoomBringInDialog";
import { RoomHandoffDialog } from "@/components/RoomHandoffDialog";
import { RoomRemoveAgentDialog } from "@/components/RoomRemoveAgentDialog";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useAddRoomAgentRequests, useHandOffRoomAgentRequests } from "@/lib/roomAddAgent";
import { useRoomHasAgentCopies } from "@/hooks/useRoomHasAgentCopies";
import { overlapWarning } from "@/lib/roomOverlap";
import {
  addRoomAgent,
  bringInPickFrom,
  patchRoomSettings,
  roomAgentState,
  roomMembersKey,
  roomMemberSummary,
  roomTypingText,
  useRoomMembers,
  useRoomWork,
  type RoomAgent,
} from "@/lib/roomMembers";
import { Link, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { AVATAR_INITIALS_CLASS, userAvatarStyle, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";
import { MobileHeaderButton } from "@/shell/MobileHeaderButton";

export { RoomAgentMark };

/** A person's initials circle, colored like their messages. */
export function RoomPersonAvatar({ id, name }: { id: string; name: string }) {
  return (
    <Avatar size="sm" aria-label={name}>
      <AvatarFallback
        className={cn("font-medium", AVATAR_INITIALS_CLASS)}
        style={userAvatarStyle(id)}
      >
        {userInitials(name)}
      </AvatarFallback>
    </Avatar>
  );
}

/** A person's initials in a circle the size of a menu row icon. */
export function RoomPersonInitials({
  id,
  name,
  className,
}: {
  id: string;
  name: string;
  className?: string;
}) {
  return (
    <span
      aria-hidden
      className={cn(
        "flex size-3.5 shrink-0 items-center justify-center rounded-full text-[7px] font-medium leading-none",
        AVATAR_INITIALS_CLASS,
        className,
      )}
      style={userAvatarStyle(id)}
    >
      {userInitials(name)}
    </span>
  );
}

const SECTION_CLASS = "px-1.5 pt-1 pb-0.5 text-sm font-medium text-muted-foreground";
const ROW_CLASS = "flex items-center gap-2 rounded-md px-1.5 py-1 text-ui text-foreground";

/**
 * "N people · N agents" with an avatar stack beside the room title. Opens the
 * member list, where agents can be added or removed. Renders nothing when
 * the server has no shared rooms. ``compact`` is the phone and tablet header's version:
 * a count that opens the same list, with Land in it.
 */
export function RoomMembersButton({
  sessionId,
  compact = false,
}: {
  sessionId: string;
  compact?: boolean;
}) {
  const members = useRoomMembers(sessionId);
  const queryClient = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(false);
  const [choosing, setChoosing] = useState(false);
  useAddRoomAgentRequests(
    sessionId,
    useCallback(() => {
      setOpen(true);
      setChoosing(true);
    }, []),
  );
  const [name, setName] = useState("");
  const [handingOff, setHandingOff] = useState<RoomAgent | null>(null);
  useHandOffRoomAgentRequests(sessionId, setHandingOff);
  const [removing, setRemoving] = useState<RoomAgent | null>(null);
  const collaboration = isFeatureEnabled(useServerInfo(), "room_collaboration");
  const [showingWork, setShowingWork] = useState(false);
  const hasCopies = useRoomHasAgentCopies(compact ? sessionId : null);
  // Land keeps following its run while the list is closed, so it stays mounted in its own node.
  const [landHost] = useState(() => document.createElement("div"));
  const landSlot = useCallback((node: HTMLElement | null) => node?.append(landHost), [landHost]);
  // `zof-neutral room --bring` opens the room here, since only a signed-in browser may say yes.
  const [params] = useSearchParams();
  const replaceParams = useReplaceSearchParams();
  const bringing = bringInPickFrom(params);
  const closeBringIn = () => {
    const next = new URLSearchParams(params);
    for (const key of ["bring", "session", "host", "brief_only"]) next.delete(key);
    replaceParams(next);
  };
  if (!members) return null;

  const change = async (action: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
      setChoosing(false);
      setName("");
      await queryClient.invalidateQueries({ queryKey: roomMembersKey(sessionId) });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const stackAgents = [
    ...(members.zof ? [{ key: "zof", name: "Zof", harness: undefined, zof: true }] : []),
    ...members.agents.map((agent) => ({ ...agent, zof: false })),
  ];
  const stack: AvatarStackItem[] = [
    ...members.people.map((person) => ({
      id: `person:${person.id}`,
      name: person.name,
      avatar: <RoomPersonAvatar id={person.id} name={person.name} />,
    })),
    ...stackAgents.map((agent) => ({
      id: `agent:${agent.key}`,
      name: agent.name,
      avatar: (
        <Avatar size="sm" aria-label={agent.name}>
          <span className="flex size-full items-center justify-center rounded-full bg-background">
            <RoomAgentMark harness={agent.harness} zof={agent.zof} className="size-4" />
          </span>
        </Avatar>
      ),
    })),
  ];
  const summary = roomMemberSummary(members);
  // What can be added leads; the rest still says why it can't.
  const choices = members.addable.toSorted((a, b) => Number(!!a.blocked) - Number(!!b.blocked));

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) {
          // An agent installed or signed in since the last read can now be added.
          void queryClient.invalidateQueries({ queryKey: roomMembersKey(sessionId) });
        } else {
          setChoosing(false);
          setName("");
          setError(null);
        }
      }}
    >
      <PopoverTrigger asChild>
        {compact ? (
          <MobileHeaderButton
            type="button"
            data-testid="room-members-trigger"
            aria-label={`Room members: ${summary}`}
            className="text-muted-foreground"
          >
            <UsersIcon className="size-4 max-md:size-5" aria-hidden />
            <span className="ml-0.5 text-sm tabular-nums" aria-hidden>
              {stack.length}
            </span>
          </MobileHeaderButton>
        ) : (
          <button
            type="button"
            data-testid="room-members-trigger"
            aria-label={`Room members: ${summary}`}
            data-layout="header"
            className="flex min-w-0 shrink items-center gap-2 rounded-md px-1 py-0.5 text-sm text-muted-foreground hover:bg-muted hover:text-foreground"
          >
            {/* The header narrows as side panels open: the summary goes first, then the avatars. */}
            <UsersIcon className="size-4 shrink-0 @[30rem]/chat-header:hidden" aria-hidden />
            <span className="tabular-nums @[30rem]/chat-header:hidden" aria-hidden>
              {stack.length}
            </span>
            <span className="hidden truncate whitespace-nowrap @[44rem]/chat-header:inline">
              {summary}
            </span>
            <AvatarStack items={stack} overlap className="hidden @[30rem]/chat-header:flex" />
          </button>
        )}
      </PopoverTrigger>
      <PopoverContent
        align={compact ? "end" : "start"}
        collisionPadding={compact ? 16 : undefined}
        // The first control is "Remove", so the list itself takes the focus.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          (event.currentTarget as HTMLElement).focus();
        }}
        // Land's progress and errors show in this list, so it stays open behind Land's dialog.
        onFocusOutside={(event) => {
          const target = event.detail.originalEvent.target;
          if (target instanceof Element && target.closest("[data-room-land-confirm]")) {
            event.preventDefault();
          }
        }}
        data-testid="room-members-panel"
        className={cn(
          "menu-surface max-h-(--radix-popover-content-available-height) w-96 max-w-[calc(100vw-2rem)] overflow-y-auto rounded-[12px] p-2 ring-0",
          compact && "[&_button:not([role=switch])]:mobile-touch-target",
        )}
      >
        <div className={SECTION_CLASS}>People</div>
        {members.people.map((person) => (
          <div key={person.id} className={ROW_CLASS} data-testid="room-person">
            <RoomPersonAvatar id={person.id} name={person.name} />
            <span className="min-w-0 flex-1 truncate">{person.name}</span>
            {person.role === "owner" && (
              <span className="shrink-0 text-micro text-muted-foreground">owner</span>
            )}
          </div>
        ))}
        <div className={cn(SECTION_CLASS, "mt-1")}>Agents</div>
        {members.zof && (
          <div className={ROW_CLASS} data-testid="room-agent">
            <RoomAgentMark zof className="size-5" />
            <span className="min-w-0 flex-1 truncate">Zof</span>
          </div>
        )}
        {members.agents.map((agent) => (
          <AgentRow
            key={agent.key}
            roomId={sessionId}
            agent={agent}
            disabled={busy}
            onHandOff={collaboration && agent.canHandOff ? () => setHandingOff(agent) : undefined}
            onRemove={() => setRemoving(agent)}
          />
        ))}
        {members.addable.length > 0 &&
          (choosing ? (
            <div className="mt-1 border-t border-border pt-1">
              <Input
                aria-label="Agent name (optional)"
                placeholder="Name it, e.g. frontend (optional)"
                value={name}
                disabled={busy}
                onChange={(event) => setName(event.target.value)}
                className="my-1 h-8"
              />
              {choices.map((choice) => (
                <button
                  key={choice.harness}
                  type="button"
                  disabled={busy || choice.blocked !== undefined}
                  onClick={() =>
                    void change(() => addRoomAgent(sessionId, choice.harness, name.trim()))
                  }
                  className={cn(
                    ROW_CLASS,
                    "w-full text-left enabled:hover:bg-muted dark:enabled:hover:bg-muted/50",
                  )}
                >
                  <RoomAgentMark
                    harness={choice.harness}
                    className={cn("size-5", choice.blocked && "opacity-50")}
                  />
                  <span className="min-w-0 flex-1">
                    <span className={cn("block truncate", choice.blocked && "opacity-50")}>
                      {choice.name}
                    </span>
                    {choice.blocked && (
                      <span className="block text-sm text-muted-foreground">{choice.blocked}</span>
                    )}
                    {!choice.blocked && choice.note && (
                      <span className="block text-sm text-muted-foreground">{choice.note}</span>
                    )}
                  </span>
                </button>
              ))}
            </div>
          ) : (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={busy}
              onClick={() => setChoosing(true)}
              className="mt-1 w-full justify-start gap-2 px-1.5 text-ui"
            >
              <PlusIcon className="size-3.5" aria-hidden />
              Add agent
            </Button>
          ))}
        {members.canManage && members.settings && (
          <div className="mt-1 border-t border-border pt-1">
            <label className={cn(ROW_CLASS, "cursor-pointer")}>
              <span className="min-w-0 flex-1">
                <span className="block">Share work through the remote</span>
                <span className="block text-sm text-muted-foreground">
                  Push each agent&apos;s work after every turn, new and unsaved files included, and
                  warn early when it conflicts.
                </span>
              </span>
              <Switch
                aria-label="Share work through the remote"
                checked={members.settings.push}
                disabled={busy}
                onCheckedChange={(push) =>
                  void change(() => patchRoomSettings(sessionId, { push }))
                }
              />
            </label>
          </div>
        )}
        {compact && <div ref={landSlot} className="empty:hidden" />}
        {compact && hasCopies && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => setShowingWork(true)}
            className="w-full justify-start gap-2 px-1.5 text-ui"
          >
            <FileDiffIcon className="size-3.5" aria-hidden />
            Changes and activity
          </Button>
        )}
        {error && (
          <p role="alert" className="px-1.5 pt-1 text-sm text-destructive">
            {error}
          </p>
        )}
      </PopoverContent>
      {handingOff && (
        <RoomHandoffDialog
          open
          onOpenChange={(next) => !next && setHandingOff(null)}
          sessionId={sessionId}
          agent={handingOff}
          addable={members.addable}
          onStarted={() =>
            void queryClient.invalidateQueries({ queryKey: roomMembersKey(sessionId) })
          }
        />
      )}
      {bringing && (
        <RoomBringInDialog
          key={`${bringing.hostId}:${bringing.source}:${bringing.sessionId}`}
          sessionId={sessionId}
          pick={bringing}
          briefOnly={params.get("brief_only") === "1"}
          onClose={closeBringIn}
          onStarted={() =>
            void queryClient.invalidateQueries({ queryKey: roomMembersKey(sessionId) })
          }
        />
      )}
      {removing && (
        <RoomRemoveAgentDialog
          room={sessionId}
          agent={removing}
          onClose={() => setRemoving(null)}
        />
      )}
      {compact && (
        <RoomWorkDialog room={sessionId} open={showingWork} onOpenChange={setShowingWork} />
      )}
      {compact && createPortal(<RoomLandButton key={sessionId} sessionId={sessionId} />, landHost)}
    </Popover>
  );
}

function AgentRow({
  roomId,
  agent,
  disabled,
  onHandOff,
  onRemove,
}: {
  roomId: string;
  agent: RoomAgent;
  disabled: boolean;
  /** Present only when the viewer may hand this agent's work off. */
  onHandOff?: () => void;
  onRemove: () => void;
}) {
  return (
    <div className={ROW_CLASS} data-testid="room-agent">
      <RoomAgentMark harness={agent.harness} className="size-5" />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          {/* Names wrap: cut short, two agents of one kind would look the same.
              Its own session holds its copy of the files, for the one person who can open it. */}
          {agent.sessionId && agent.sessionId !== roomId ? (
            <Link
              to={`/c/${encodeURIComponent(agent.sessionId)}`}
              title={`Open ${agent.name}'s session`}
              className="flex min-w-0 items-center underline-offset-2 mobile-touch-target hover:underline focus-visible:underline"
            >
              <span className="min-w-0 break-words">{agent.name}</span>
            </Link>
          ) : (
            <span className="min-w-0 break-words">{agent.name}</span>
          )}
          {agent.takesUntagged && (
            <span className="shrink-0 rounded border border-border px-1 text-micro text-muted-foreground">
              default
            </span>
          )}
        </div>
        <div className="truncate text-sm text-muted-foreground">
          {roomAgentState(agent)}
          {agent.addedByName && ` · added by ${agent.addedByName}`}
        </div>
      </div>
      {onHandOff && (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={disabled}
          onClick={onHandOff}
          aria-label={agent.takesUntagged ? `Switch ${agent.name}` : `Hand off ${agent.name}`}
          className="shrink-0 gap-1 px-1.5 text-sm text-muted-foreground"
        >
          <ArrowRightLeftIcon className="size-3.5" aria-hidden />
          {agent.takesUntagged ? "Switch" : "Hand off"}
        </Button>
      )}
      {agent.removable && (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={disabled}
          onClick={onRemove}
          aria-label={`Remove ${agent.name}`}
          className="shrink-0 px-1.5 text-sm text-muted-foreground"
        >
          Remove
        </Button>
      )}
    </div>
  );
}

/** "Claude Code is typing…" just above the composer while a room agent works. */
export function RoomTypingIndicator({ sessionId }: { sessionId: string | null }) {
  const text = roomTypingText(useRoomMembers(sessionId));
  if (!text) return null;
  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="room-typing"
      className="mx-3 select-none px-1 pb-1 text-xs text-muted-foreground"
    >
      {text}
    </div>
  );
}

/**
 * "Claude Code is already changing web/src/pay.ts." above the composer, when the draft
 * tags an agent into a path another agent in the room is changing. It never blocks sending.
 */
export function RoomOverlapWarning({
  sessionId,
  text,
}: {
  sessionId: string | null;
  text: string;
}) {
  const members = useRoomMembers(sessionId);
  const agents = members?.agents ?? [];
  const paths = useRoomWork(sessionId, agents.length > 1 && text.includes("@"));
  const warning = agents.length > 1 ? overlapWarning(text, agents, paths) : null;
  if (!warning) return null;
  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="room-overlap"
      className="mx-3 select-none px-1 pb-1 text-xs text-muted-foreground"
    >
      {warning}
    </div>
  );
}
