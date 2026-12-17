// One turn's changes on the shared diff review, from the patches kept with its reply, so anyone
// who can read the chat can read them, even after the agent's computer is gone.

import { useCallback, useMemo, useRef, useState } from "react";
import { DiffReview } from "@/components/diff-review/DiffReview";
import { useSavedWrapLines } from "@/hooks/useSavedWrapLines";
import type { RoomAgentFileChange } from "@/lib/conversationItems";
import { useFileViewPreference, writeFileViewPreference } from "@/lib/fileViewPreferences";
import { useFindSurface } from "@/lib/findRouting";
import { turnReview } from "@/lib/turnPatch";

export function TurnDiffReview({
  turnId,
  files,
  revealPath,
  active,
}: {
  turnId: string;
  files: readonly RoomAgentFileChange[];
  /** The file to scroll to. */
  revealPath?: string;
  /** False while mounted but hidden; its ⌘K commands are withdrawn. */
  active: boolean;
}) {
  const review = useMemo(() => turnReview(files), [files]);
  const layout = useFileViewPreference("diffLayout");
  const [wrapLines, changeWrapLines] = useSavedWrapLines();
  const [findOpen, setFindOpen] = useState(false);
  const [findFocusRequest, setFindFocusRequest] = useState(0);
  const shell = useRef<HTMLDivElement>(null);
  const isFindActive = useCallback(
    () => shell.current?.contains(document.activeElement) ?? false,
    [],
  );
  useFindSurface({
    isActive: isFindActive,
    openFind: () => {
      setFindOpen(true);
      setFindFocusRequest((request) => request + 1);
    },
  });
  return (
    <div ref={shell} className="min-h-0 flex-1" data-testid="turn-diff-review">
      <DiffReview
        key={turnId}
        diagnosticsView="turn"
        files={review.files}
        contents={review.contents}
        onRetry={() => undefined}
        revealPath={revealPath}
        layout={layout}
        onLayoutChange={(next) => writeFileViewPreference("diffLayout", next)}
        wrapLines={wrapLines}
        onWrapLinesChange={changeWrapLines}
        commandHeading="Changes"
        commandsActive={active}
        findOpen={findOpen}
        findFocusRequest={findFocusRequest}
        onFindClose={() => setFindOpen(false)}
        emptyMessage="This turn didn’t change any files."
        viewedMarks={false}
      />
    </div>
  );
}
