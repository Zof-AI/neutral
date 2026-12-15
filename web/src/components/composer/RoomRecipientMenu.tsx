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

/**
 * "To Claude Code · Menu finisher" above the message box on small screens, where the menu's
 * button is only a logo. The room's own agent needs no line: it is who messages go to anyway.
 */
export function RoomRecipientLine({ recipient }: { recipient: RoomAgent | null }) {
  if (!recipient || recipient.isDefault) return null;
  return (
    <div
      data-testid="room-recipient"
      className="mx-3 px-1 pb-1 text-xs break-words text-muted-foreground select-none min-[1181px]:hidden"
    >
      To {recipient.name}
    </div>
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
  onPick: (agentKey: string) => void;
  /** Left out where the person can't add an agent. */
  onAdd?: () => void;
}) {
  return (
    <>
      <PickerSectionHeader>Send to</PickerSectionHeader>
      <DropdownMenuRadioGroup value={recipient.key} onValueChange={onPick}>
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
