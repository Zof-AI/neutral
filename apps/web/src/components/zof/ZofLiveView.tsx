import { useEffect, useRef, useState } from "react";
import { EyeIcon, EyeOffIcon, PauseCircleIcon, SquareIcon } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import {
  ZOF_LIVE_IDLE,
  type ZofLiveDeps,
  ZofLiveSession,
  zofBrowserDeps,
  type ZofLiveKind,
  type ZofLiveState,
} from "@/lib/zofLiveView";

/** A quick switch to another tab keeps the lease, so the view is there on return. */
export const HIDDEN_GRACE_MS = 10_000;

const WORDS: Readonly<Record<Exclude<ZofLiveKind, "live">, string>> = {
  connecting: "Connecting to the test…",
  starting: "The live view is starting.",
  paused: "Paused, retrying.",
  hidden: "Hidden while a secret is on screen.",
  unsteady: "This frame can’t be shown safely yet.",
  busy: "Too many people are watching. Trying again shortly.",
  ended: "The run has ended.",
  link: "Link your Zof account to watch this run.",
  viewOnly: "You can only view this room, so its live view is off for you.",
  denied: "You can’t watch this run.",
  off: "Live view isn’t available for this run.",
};

function stateIcon(kind: ZofLiveKind) {
  if (kind === "live") return <EyeIcon aria-hidden className="size-4 shrink-0 text-primary" />;
  if (kind === "hidden" || kind === "unsteady")
    return <EyeOffIcon aria-hidden className="size-4 shrink-0" />;
  if (
    kind === "ended" ||
    kind === "denied" ||
    kind === "off" ||
    kind === "link" ||
    kind === "viewOnly"
  ) {
    return <SquareIcon aria-hidden className="size-4 shrink-0" />;
  }
  if (kind === "paused" || kind === "busy")
    return <PauseCircleIcon aria-hidden className="size-4 shrink-0" />;
  return <Spinner aria-hidden className="shrink-0" />;
}

/**
 * A Zof test run's screen, live, while it runs. View only: Zof drives, the person watches.
 * Watches only while the tab is visible, and ends the lease when the page goes away.
 */
export function ZofLiveView({
  runId,
  sessionId = null,
  title = "Live view",
  onEnded,
  deps,
}: {
  runId: string;
  /** The room this view sits in; the server then requires edit access to it. */
  sessionId?: string | null;
  title?: string;
  /** Called once the run's screen is gone for good, so the owner can show the result instead. */
  onEnded?: () => void;
  deps?: ZofLiveDeps;
}) {
  const [state, setState] = useState<ZofLiveState>(ZOF_LIVE_IDLE);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const measured = () => {
      const width = box.current?.clientWidth ?? 0;
      return width > 0 ? width * (window.devicePixelRatio || 1) : null;
    };
    const session = new ZofLiveSession(runId, sessionId, setState, {
      ...(deps ?? zofBrowserDeps()),
      width: deps?.width ?? measured,
    });
    let grace: ReturnType<typeof setTimeout> | null = null;
    const onVisibility = () => {
      if (grace) clearTimeout(grace);
      grace = null;
      if (document.visibilityState === "hidden")
        grace = setTimeout(() => session.stop(), HIDDEN_GRACE_MS);
      else session.start();
    };
    const onPageHide = () => session.stop();
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    if (document.visibilityState !== "hidden") session.start();
    return () => {
      if (grace) clearTimeout(grace);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", onPageHide);
      session.dispose();
    };
  }, [runId, sessionId, deps]);

  const ended = state.kind === "ended";
  useEffect(() => {
    if (ended) onEnded?.();
  }, [ended, onEnded]);

  const live = state.kind === "live" && state.frameUrl !== null;
  return (
    <Card aria-label={title} data-live-state={state.kind} className="min-w-0 gap-3 py-4">
      <CardHeader className="flex min-w-0 flex-wrap items-center justify-between gap-2 px-4">
        <CardTitle className="min-w-0 text-sm">{title}</CardTitle>
        <span
          role="status"
          className="inline-flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground"
        >
          {stateIcon(state.kind)}
          <span className="min-w-0 break-words">
            {live
              ? "Watching"
              : (state.note ?? WORDS[state.kind === "live" ? "connecting" : state.kind])}
          </span>
        </span>
      </CardHeader>
      <CardContent className="px-4">
        <div
          ref={box}
          className="relative aspect-[1280/800] w-full overflow-hidden rounded-md border border-border bg-muted"
        >
          {state.frameUrl ? (
            <img
              src={state.frameUrl}
              alt="The test’s screen, live"
              referrerPolicy="no-referrer"
              className={cn("h-full w-full object-contain", !live && "opacity-60")}
            />
          ) : (
            <p className="absolute inset-0 flex items-center justify-center px-4 text-center text-sm text-muted-foreground">
              {state.kind === "live" ? WORDS.connecting : (state.note ?? WORDS[state.kind])}
            </p>
          )}
        </div>
        <p className="mt-2 text-xs text-muted-foreground">View only.</p>
      </CardContent>
    </Card>
  );
}
