import { BotIcon } from "lucide-react";
import { SpeakerMark } from "@/components/blocks/ReplySpeakerLogo";
import { roomAgentSpeaker } from "@/lib/roomMembers";
import { cn } from "@/lib/utils";

/** An agent's logo, or Zof's mark, sized by ``className``. */
export function RoomAgentMark({
  harness,
  zof = false,
  className,
}: {
  harness?: string;
  zof?: boolean;
  className?: string;
}) {
  const speaker = zof ? "Zof" : harness ? roomAgentSpeaker(harness) : undefined;
  if (!speaker) {
    return <BotIcon aria-hidden className={cn("text-slate-500 dark:text-slate-400", className)} />;
  }
  return <SpeakerMark speaker={speaker} className={cn("rounded object-contain", className)} />;
}
