import { PlusIcon } from "lucide-react";
import { RoomAgentMark } from "@/components/RoomAgentMark";
import { PickerSectionHeader } from "@/components/composer/HarnessMenuRow";
import {
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import { roomAgentState, type RoomAgent } from "@/lib/roomMembers";
import type { RoomRecipient } from "@/lib/roomRecipient";
import { cn } from "@/lib/utils";

/**
 * "To Claude Code · Menu finisher" above the message box on small screens, where the menu's
 * button is only a logo. The room's own agent needs no line: it is who messages go to anyway.
 * On every screen it says when the picked agent is gone, so messages never change hands silently.
 */
export function RoomRecipientLine({
  recipient,
  lost,
  commandFor,
}: Pick<RoomRecipient, "recipient" | "lost"> & {
  /** Who takes the command in the message box, when that isn't the picked agent. */
  commandFor?: string | null;
}) {
  if (!recipient && !lost) return null;
  const notice = lost ?? (commandFor ? `Commands go to ${commandFor}.` : null);
  return (
    <>
      {/* Stays mounted, so a screen reader announces the notice when it appears. */}
      <div
        role="status"
        data-testid="room-recipient-notice"
        className={cn("mx-3 px-1 text-xs break-words text-foreground", notice && "pb-1")}
      >
        {notice}
      </div>
      {!notice && recipient && !recipient.isDefault && (
        <div
          data-testid="room-recipient"
          className="mx-3 px-1 pb-1 text-xs break-words text-muted-foreground select-none min-[1181px]:hidden"
        >
          To {recipient.name}
        </div>
      )}
    </>
  );
}

/** The room's agents in the composer's menu: the checked one gets the next untagged message. */
export function RoomRecipientMenu({
  agents,
  recipient,
  onPick,
  onAdd,
}: {
  agents: readonly RoomAgent[];
  recipient: RoomAgent;
  onPick: (agent: RoomAgent) => void;
  /** Left out where the person can't add an agent. */
  onAdd?: () => void;
}) {
  return (
    <>
      <PickerSectionHeader>Send to</PickerSectionHeader>
      <DropdownMenuRadioGroup
        value={recipient.key}
        onValueChange={(key) => {
          const picked = agents.find((agent) => agent.key === key);
          if (picked) onPick(picked);
        }}
      >
        {agents.map((agent) => (
          <DropdownMenuRadioItem
            key={agent.key}
            value={agent.key}
            disabled={agent.handedOff}
            className="mobile-touch-target min-h-8 items-center gap-2 rounded-lg text-13"
          >
            <RoomAgentMark harness={agent.harness} className="size-4 shrink-0" />
            {/* Wraps: cut short, two agents of one kind would look the same. */}
            <span className="min-w-0 flex-1 break-words whitespace-normal">{agent.name}</span>
            <span className="shrink-0 text-xs text-muted-foreground">{roomAgentState(agent)}</span>
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
      {onAdd && (
        <DropdownMenuItem
          onSelect={onAdd}
          className="mobile-touch-target min-h-8 items-center gap-2 rounded-lg text-13"
        >
          <PlusIcon className="size-4" aria-hidden />
          Add agent…
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator />
    </>
  );
}
