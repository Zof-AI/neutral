import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Loader2Icon } from "lucide-react";
import { RoomAgentMark } from "@/components/RoomAgentMark";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import {
  type BringInDraft,
  type BringInPick,
  briefSize,
  FOLDER_CHANGED,
  fetchBringInPreview,
  HANDOFF_BRIEF_CAP,
  postBringIn,
} from "@/lib/roomMembers";
import { ApiError } from "@/lib/sessionsApi";

const KIND = { claude: "Claude Code", codex: "Codex" } as const;

function reason(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.message || fallback;
  return err instanceof Error && err.message ? err.message : fallback;
}

/**
 * The signed-in person's review of work `zof-neutral room --bring` asked to bring in: the brief,
 * the files that come and those that stay. Only this browser's Start brings it in.
 */
export function RoomBringInDialog({
  sessionId,
  pick,
  briefOnly: askedBriefOnly,
  onClose,
  onStarted,
}: {
  sessionId: string;
  pick: BringInPick;
  briefOnly: boolean;
  onClose: () => void;
  onStarted?: () => void;
}) {
  const ids = useId();
  const kind = KIND[pick.source];
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Set when Start found the folder changed: the listing below is the new one.
  const [changed, setChanged] = useState<string | null>(null);

  const draft = useQuery({
    queryKey: [
      "room-bring-in",
      sessionId,
      pick.hostId,
      pick.source,
      pick.sessionId,
      askedBriefOnly,
    ],
    queryFn: ({ signal }) => fetchBringInPreview(sessionId, pick, signal, askedBriefOnly),
    // Never stale: a refetch on focus would replace what the person is reviewing.
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  });
  const data = draft.data;
  // An edit belongs to the listing it was made on; a new listing starts from its own brief.
  const [edit, setEdit] = useState<{ on: BringInDraft; text: string } | null>(null);
  const brief = edit !== null && edit.on === data ? edit.text : (data?.brief ?? "");
  const setBrief = (text: string) => data && setEdit({ on: data, text });

  const briefOnly = askedBriefOnly || (data !== undefined && !data.sameRepo);
  const size = briefSize(brief);
  const ready = draft.isSuccess && !draft.isFetching;
  const blocker = !ready
    ? null
    : size.over
      ? `Shorten the brief to ${HANDOFF_BRIEF_CAP.toLocaleString("en-US")} characters or fewer to start.`
      : brief.trim() === ""
        ? "Write a brief for the new agent."
        : null;
  const shownError =
    error ?? (draft.isError ? reason(draft.error, "Couldn't read the session. Try again.") : null);

  const startBringIn = async () => {
    if (!data) return;
    setBusy(true);
    setError(null);
    try {
      await postBringIn(sessionId, pick, { brief, tree: data.tree, briefOnly });
      onStarted?.();
      onClose();
    } catch (err) {
      if (err instanceof ApiError && err.code === FOLDER_CHANGED) {
        // Nothing was copied: list what the folder holds now, for a fresh review.
        setChanged(err.message);
        await draft.refetch();
      } else {
        setError(reason(err, "Couldn't reach the server. Try again."));
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(next) => !next && !busy && onClose()}>
      <DialogContent
        className="flex max-h-[calc(100dvh-2rem)] flex-col sm:max-w-xl"
        data-testid="room-bring-in-dialog"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <RoomAgentMark
              harness={pick.source === "codex" ? "codex-native" : "claude-native"}
              className="size-5"
            />
            Bring in your {kind} work
          </DialogTitle>
          <DialogDescription>
            {briefOnly
              ? `A new ${kind} agent joins the room with this brief and runs as you. Its files stay on your computer.`
              : `A new ${kind} agent joins the room on a copy of this work and runs as you. Your folder and your session stay as they are.`}
          </DialogDescription>
        </DialogHeader>

        <div className="-mx-1 grid min-h-0 flex-1 gap-4 overflow-y-auto px-1">
          {changed && (
            <p role="status" className="text-sm text-warning">
              {changed}
            </p>
          )}
          {data && !data.sameRepo && data.briefOnlyReason && (
            <p className="text-sm text-muted-foreground">{data.briefOnlyReason}</p>
          )}

          <div className="grid gap-1.5">
            <label htmlFor={`${ids}-brief`} className="text-sm font-medium">
              Brief for the new agent
            </label>
            {draft.isPending ? (
              <p className="flex items-center gap-2 text-sm text-muted-foreground">
                <Loader2Icon className="size-3.5 animate-spin" aria-hidden />
                Reading the session…
              </p>
            ) : (
              <Textarea
                id={`${ids}-brief`}
                value={brief}
                disabled={busy || !ready}
                onChange={(e) => setBrief(e.target.value)}
                className="min-h-32 max-h-[40dvh] font-mono text-xs max-md:max-h-[28dvh]"
              />
            )}
            {ready && (
              <span
                className={size.over ? "text-sm text-destructive" : "text-sm text-muted-foreground"}
              >
                {size.line}
              </span>
            )}
            {blocker && <p className="text-sm text-destructive">{blocker}</p>}
          </div>

          {data && !briefOnly && (
            <div className="grid gap-1">
              <p className="text-sm font-medium">Files that come in</p>
              {data.files.length === 0 ? (
                <p className="text-sm text-muted-foreground">No files changed.</p>
              ) : (
                <ul className="grid gap-0.5 text-sm">
                  {data.files.map((file) => (
                    <li key={file.path} className="flex items-center gap-2">
                      <span className="min-w-0 flex-1 truncate font-mono text-xs">{file.path}</span>
                      {file.added !== null && file.removed !== null && (
                        <span className="text-xs text-muted-foreground">
                          +{file.added} −{file.removed}
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {data && !briefOnly && data.withheld.length > 0 && (
            <div className="grid gap-1">
              <p className="text-sm font-medium">Left out (looks like secrets)</p>
              <ul className="grid gap-0.5">
                {data.withheld.map((path) => (
                  <li key={path} className="truncate font-mono text-xs text-muted-foreground">
                    {path}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {shownError && (
            <p role="alert" className="text-sm text-destructive">
              {shownError}
            </p>
          )}
        </div>

        <DialogFooter>
          <Button
            variant="outline"
            disabled={busy}
            onClick={onClose}
            className="mobile-touch-target"
          >
            Cancel
          </Button>
          <Button
            disabled={busy || !ready || blocker !== null}
            onClick={() => void startBringIn()}
            className="mobile-touch-target"
          >
            {busy && <Loader2Icon className="size-3.5 animate-spin" aria-hidden />}
            {briefOnly ? "Send the brief" : "Start"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
