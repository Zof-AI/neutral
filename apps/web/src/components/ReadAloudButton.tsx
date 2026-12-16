import { SquareIcon, Volume2Icon } from "lucide-react";
import { useEffect } from "react";
import { MessageAction } from "@/components/ai-elements/message";
import { getSpeakingId, stopReadAloud, useReadAloud } from "@/lib/readAloud";

/** Speaks `text` on click only; `text` may be a function so long replies are read only when asked. */
export function ReadAloudButton({ id, text }: { id: string; text: string | (() => string) }) {
  const { supported, speakingId, speak, stop } = useReadAloud();
  const speaking = speakingId === id;
  useEffect(
    () => () => {
      if (getSpeakingId() === id) stopReadAloud();
    },
    [id],
  );
  if (!supported) return null;
  const label = speaking ? "Stop reading" : "Read aloud";
  return (
    <MessageAction
      tooltip={label}
      aria-pressed={speaking}
      size="icon-xxs"
      className="max-md:size-8"
      onClick={() => (speaking ? stop() : speak(id, typeof text === "function" ? text() : text))}
    >
      {speaking ? <SquareIcon size={14} /> : <Volume2Icon size={14} />}
    </MessageAction>
  );
}
