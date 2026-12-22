import { useEffect, useRef, useState } from "react";
import { InfoIcon } from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { useSessionCommandCheck } from "@/hooks/usePolicies";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";

const CHECKED_AGENTS_DOCS =
  "https://github.com/Zof-AI/neutral/blob/main/docs/POLICIES.md#which-agents-are-checked-before-a-command-runs";

/** One line saying which commands a policy can't check; nothing when it checks them all. */
export function CommandCheckNotice({
  notice,
  className,
}: {
  notice: string | null | undefined;
  className?: string;
}) {
  if (!notice) return null;
  return (
    <Alert role="note" className={className}>
      <InfoIcon className="text-muted-foreground" />
      <AlertDescription className="text-sm">
        {notice}{" "}
        <a href={CHECKED_AGENTS_DOCS} target="_blank" rel="noreferrer">
          Learn more
        </a>
      </AlertDescription>
    </Alert>
  );
}

/** The line in a session whose command policies can't check every command. */
export function SessionCommandCheckNotice({
  notice,
  className,
}: {
  notice: string | null | undefined;
  className?: string;
}) {
  return (
    <CommandCheckNotice
      notice={notice}
      className={cn("mx-auto w-fit border-transparent bg-transparent", className)}
    />
  );
}

/**
 * That line, and whether it is new since the person's last message. A new one belongs below the
 * messages, where they are reading; otherwise it goes at the start of the session.
 */
export function useSessionCommandCheckNotice(
  sessionId: string | null | undefined,
  lastMessageId: string | undefined,
) {
  const { data, refetch } = useSessionCommandCheck(sessionId);
  const sessionStatus = useChatStore((state) => state.sessionStatus);
  // Whether an agent is checked can change once it starts.
  const seenStatus = useRef(sessionStatus);
  useEffect(() => {
    if (seenStatus.current === sessionStatus) return;
    seenStatus.current = sessionStatus;
    if (sessionId) void refetch();
  }, [sessionId, sessionStatus, refetch]);

  const loaded = data !== undefined;
  const notice = data?.session_notice ?? null;
  const [seen, setSeen] = useState<{
    sessionId: typeof sessionId;
    notice: string | null;
    changedAfter?: string;
  }>();
  if (loaded && seen?.sessionId !== sessionId) {
    setSeen({ sessionId, notice });
  } else if (loaded && seen && seen.notice !== notice) {
    setSeen({ sessionId, notice, changedAfter: lastMessageId });
  }
  const isNew =
    lastMessageId !== undefined &&
    seen?.sessionId === sessionId &&
    seen?.changedAfter === lastMessageId;
  return { notice, isNew };
}
