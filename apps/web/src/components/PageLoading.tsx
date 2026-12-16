import { useLayoutEffect } from "react";
import { Spinner } from "@/components/ui/spinner";
import { hasOpeningScreen, holdOpeningScreen } from "@/lib/openingScreen";

const LABEL = "Loading Zof…";

/**
 * The page's loading state: the opening screen index.html already drew, or a spinner when
 * embedded in another page. `quiet` paints only the background, for a window that should
 * look already there while it boots, such as the desktop's New Agent panel.
 */
export function PageLoading({ quiet = false }: { quiet?: boolean }) {
  const opening = !quiet && hasOpeningScreen();
  useLayoutEffect(() => (opening ? holdOpeningScreen() : undefined), [opening]);
  if (opening) return null;
  if (quiet) {
    return (
      <div className="min-h-screen bg-background" role="status" aria-busy="true">
        <span className="sr-only">{LABEL}</span>
      </div>
    );
  }
  return (
    <div
      className="flex min-h-screen items-center justify-center gap-3 bg-background text-muted-foreground"
      role="status"
      aria-live="polite"
      aria-busy="true"
    >
      <Spinner className="size-5 motion-reduce:animate-none" aria-hidden="true" />
      <span>{LABEL}</span>
    </div>
  );
}

/** Loading state that fills only the app shell's content pane, leaving the sidebar usable. */
export function PaneLoading() {
  return (
    <div className="flex min-h-0 flex-1 items-center justify-center">
      <Spinner className="size-5 text-muted-foreground" aria-label="Loading" />
    </div>
  );
}
