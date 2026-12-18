import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  invalidateRoomChanges,
  type RoomChangeAuthor,
  type RoomFileChangeKind,
  undoRoomAgentWork,
} from "@/lib/roomChanges";

/** What to undo, fixed when the dialog opens so later changes can't slip in under the person. */
export interface RoomUndoRequest {
  author: RoomChangeAuthor;
  files: readonly { path: string; change: RoomFileChangeKind }[];
}

const OUTCOME: Record<RoomFileChangeKind, string> = {
  added: "is removed",
  modified: "goes back to before its changes",
  deleted: "comes back",
};

/** Confirms, file by file, what goes back in one agent's copy. */
export function RoomUndoDialog({
  room,
  request,
  onClose,
}: {
  room: string;
  request: RoomUndoRequest;
  onClose: () => void;
}) {
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { author, files } = request;
  const undo = async () => {
    setBusy(true);
    setError(null);
    try {
      await undoRoomAgentWork(
        room,
        author,
        files.map((file) => file.path),
      );
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
      // Also after a refusal: the list this person saw may be out of date.
      invalidateRoomChanges(client, room);
    }
  };
  const count = `${files.length.toLocaleString()} ${files.length === 1 ? "file" : "files"}`;
  return (
    <Dialog open onOpenChange={(open) => !open && !busy && onClose()}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] grid-rows-[auto_minmax(0,1fr)_auto_auto]">
        <DialogHeader>
          <DialogTitle>{`Undo ${author.name}'s changes to ${count}?`}</DialogTitle>
          <DialogDescription>
            {`Only ${author.name}'s own copy changes. The room's folder and other agents' work stay as they are.`}
          </DialogDescription>
        </DialogHeader>
        <ul
          aria-label="What goes back"
          tabIndex={0}
          className="min-h-0 overflow-y-auto rounded-md border border-border px-3 py-2 text-sm"
        >
          {files.map((file) => (
            <li key={file.path} className="py-0.5 break-words">
              <span className="font-mono text-foreground">{file.path}</span>{" "}
              <span className="text-muted-foreground">{OUTCOME[file.change]}</span>
            </li>
          ))}
        </ul>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="button" variant="destructive" disabled={busy} onClick={() => void undo()}>
            {busy ? "Undoing…" : `Undo ${count}`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
