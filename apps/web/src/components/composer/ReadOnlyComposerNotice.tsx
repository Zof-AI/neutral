import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { fetchEditAccessRequest, requestEditAccess } from "@/lib/editAccessRequest";
import { ComposerFeedbackRow } from "./ChatComposer";

const editAccessKey = (sessionId: string) => ["edit-access-request", sessionId] as const;

/** Tells a view-only member why the composer is off and lets them ask the owner for Edit. */
export function ReadOnlyComposerNotice({ sessionId }: { sessionId: string | null }) {
  const info = useServerInfo();
  // The request lands in the owner's Inbox, so it is offered only where the Inbox takes cards.
  const canRequest =
    sessionId !== null && info !== "loading" && info.inbox_items_available === true;
  return (
    <ComposerFeedbackRow
      data-testid="composer-read-only-notice"
      className="flex flex-wrap items-center gap-x-3 gap-y-1"
    >
      <span>View only. Ask the owner for edit access.</span>
      {canRequest && <EditAccessRequestButton sessionId={sessionId} />}
    </ComposerFeedbackRow>
  );
}

function EditAccessRequestButton({ sessionId }: { sessionId: string }) {
  const queryClient = useQueryClient();
  const status = useQuery({
    queryKey: editAccessKey(sessionId),
    queryFn: () => fetchEditAccessRequest(sessionId),
    staleTime: 60_000,
  });
  const request = useMutation({
    mutationFn: () => requestEditAccess(sessionId),
    onSuccess: () => queryClient.setQueryData(editAccessKey(sessionId), true),
  });
  const sent = status.data === true;
  return (
    <>
      <Button
        type="button"
        size="xs"
        variant="outline"
        disabled={sent || status.isPending}
        loading={request.isPending}
        onClick={() => request.mutate()}
        componentId="composer.request_edit_access"
      >
        {sent && <CheckIcon data-icon="inline-start" />}
        {sent ? "Request sent" : "Ask for edit access"}
      </Button>
      {request.isError && (
        <span role="alert" className="text-destructive">
          Couldn't send the request. Try again.
        </span>
      )}
    </>
  );
}
