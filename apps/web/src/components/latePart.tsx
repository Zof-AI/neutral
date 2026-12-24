import {
  useEffect,
  useLayoutEffect,
  useSyncExternalStore,
  type ComponentType,
  type ReactNode,
} from "react";
import { PaneLoading } from "@/components/PageLoading";
import { Button } from "@/components/ui/button";
import { runInIdleSlices } from "@/lib/idleWork";

export interface LatePartOptions<P> {
  /** Names the part in its failure message: "Couldn't load {name}." */
  name: string;
  /** Shown while the part loads; the pane spinner unless given. */
  loading?: ReactNode;
  /** Wraps the loading and failure states in the layout the part itself will take. */
  frame?: (content: ReactNode, props: P) => ReactNode;
  /** Adds Close to the failure message, for a part that opens over something else. */
  onClose?: (props: P) => () => void;
  /** Told when the failure message shows. */
  onFailed?: (props: P) => void;
}

export type LatePart<P> = ComponentType<P> & {
  /** Loads the part ahead of need. Never rejects: showing the part reports a failure. */
  preload: () => Promise<void>;
};

type LoadState<P> =
  { status: "loading" } | { status: "failed" } | { status: "loaded"; Component: ComponentType<P> };

/**
 * A part of the page in its own chunk. Unlike `lazy`, a failed load stays inside the part and
 * can be tried again, so it never reloads the app over an unsent draft; and once loaded it
 * renders at once, without a spinner first.
 */
export function latePart<P extends object>(
  load: () => Promise<ComponentType<P>>,
  { name, loading = <PaneLoading />, frame, onClose, onFailed }: LatePartOptions<P>,
): LatePart<P> {
  let state: LoadState<P> = { status: "loading" };
  let pending: Promise<void> | null = null;
  const listeners = new Set<() => void>();

  function set(next: LoadState<P>): void {
    state = next;
    for (const listener of [...listeners]) listener();
  }

  function start(): Promise<void> {
    if (state.status === "loaded") return Promise.resolve();
    if (pending) return pending;
    if (state.status === "failed") set({ status: "loading" });
    pending = load().then(
      (Component) => {
        pending = null;
        set({ status: "loaded", Component });
      },
      (error: unknown) => {
        pending = null;
        console.warn(`Couldn't load ${name}.`, error);
        set({ status: "failed" });
      },
    );
    return pending;
  }

  function subscribe(listener: () => void): () => void {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  }

  function Late(props: P) {
    const current = useSyncExternalStore(subscribe, () => state);
    // Also tries again when the part is opened anew after an earlier failure.
    useLayoutEffect(() => {
      void start();
    }, []);
    if (current.status === "loaded") return <current.Component {...props} />;
    const content =
      current.status === "loading" ? (
        loading
      ) : (
        <LatePartFailure
          name={name}
          onRetry={() => void start()}
          onClose={onClose?.(props)}
          onShown={() => onFailed?.(props)}
        />
      );
    return <>{frame ? frame(content, props) : content}</>;
  }
  Late.displayName = `Late(${name})`;
  return Object.assign(Late, { preload: start });
}

/**
 * Loads a late part while the browser is idle and `soon` holds, so its first use is instant
 * too; not for people whose browser asks sites to save data.
 */
export function useIdlePreload(preload: () => Promise<void>, soon: boolean): void {
  useEffect(() => {
    const { connection } = navigator as Navigator & { connection?: { saveData?: boolean } };
    if (!soon || connection?.saveData) return undefined;
    return runInIdleSlices(() => {
      void preload();
      return true;
    });
  }, [preload, soon]);
}

function LatePartFailure({
  name,
  onRetry,
  onClose,
  onShown,
}: {
  name: string;
  onRetry: () => void;
  onClose?: () => void;
  onShown: () => void;
}) {
  useEffect(() => {
    onShown();
    // Reported once per failure, not again for each new callback.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <div
      role="alert"
      className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 p-6 text-center"
    >
      <p className="max-w-md text-sm text-muted-foreground">
        Couldn&apos;t load {name}. Check your connection and try again. If the app was just updated,
        refresh the page.
      </p>
      <div className="flex flex-wrap items-center justify-center gap-2">
        <Button type="button" variant="outline" onClick={onRetry}>
          Try again
        </Button>
        {/* Some browsers never fetch a failed module twice, so retrying alone may not help. */}
        <Button type="button" variant="outline" onClick={() => location.reload()}>
          Refresh page
        </Button>
        {onClose && (
          <Button type="button" variant="ghost" onClick={onClose}>
            Close
          </Button>
        )}
      </div>
    </div>
  );
}
