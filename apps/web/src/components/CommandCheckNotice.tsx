import { InfoIcon } from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { useSessionCommandCheck } from "@/hooks/usePolicies";
import { cn } from "@/lib/utils";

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

/** The line at the start of a session whose command policies can't check every command. */
export function SessionCommandCheckNotice({
  sessionId,
  className,
}: {
  sessionId: string;
  className?: string;
}) {
  const { data } = useSessionCommandCheck(sessionId);
  return (
    <CommandCheckNotice
      notice={data?.session_notice}
      className={cn("mx-auto w-fit border-transparent bg-transparent", className)}
    />
  );
}
