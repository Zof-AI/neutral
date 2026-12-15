import { SpeakerMark } from "@/components/blocks/ReplySpeakerLogo";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { cn } from "@/lib/utils";

/** An agent's logo as the agent picker shows it, or Zof's mark, sized by ``className``. */
export function RoomAgentMark({
  harness,
  zof = false,
  className,
}: {
  harness?: string;
  zof?: boolean;
  className?: string;
}) {
  if (zof) return <SpeakerMark speaker="Zof" className={cn("rounded object-contain", className)} />;
  return <ComposerAgentIcon agent={{ name: "", harness: harness ?? null }} className={className} />;
}
