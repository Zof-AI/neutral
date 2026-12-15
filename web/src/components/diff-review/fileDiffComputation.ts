// Turns a file's before and after text into the diff the review renders. Large
// files take a while to diff, so the work runs on a worker and the page stays
// responsive; where workers aren't available it runs in place.

import { parseDiffFromFile, setLanguageOverride, type FileDiffMetadata } from "@pierre/diffs";
import { hashText } from "@/lib/textHash";
import { syntaxLanguage } from "./diffReviewModel";

export interface FileDiffRequest {
  path: string;
  /** Content before the change; null for an added file. */
  before: string | null;
  /** Content after the change; null for a deleted file. */
  after: string | null;
  ignoreWhitespace: boolean;
  /** Distinguishes revisions of the same file for the renderer's caches. */
  revision: string;
}

/**
 * The renderer's cache key for one side. The highlighting workers outlive a review and serve every
 * review in the window, so the key names the text itself, not just where it came from.
 */
function sideCacheKey(revision: string, side: "before" | "after", contents: string): string {
  return `${revision}:${side}:${contents.length}:${hashText(contents)}`;
}

/** Diff `request` synchronously. Throws when the diff library rejects the input. */
export function computeFileDiff(request: FileDiffRequest): FileDiffMetadata {
  const { path, before, after, revision } = request;
  const fileDiff = parseDiffFromFile(
    before === null
      ? null
      : { name: path, contents: before, cacheKey: sideCacheKey(revision, "before", before) },
    after === null
      ? null
      : { name: path, contents: after, cacheKey: sideCacheKey(revision, "after", after) },
    request.ignoreWhitespace ? { ignoreWhitespace: true } : undefined,
    true,
  );
  return setLanguageOverride(fileDiff, syntaxLanguage(path));
}

export interface FileDiffWorkerRequest {
  id: number;
  request: FileDiffRequest;
}

/** `started` is the worker's first word, before it takes any file. */
export type FileDiffWorkerResponse =
  { started: true } | { id: number; fileDiff: FileDiffMetadata } | { id: number; error: string };

/** Computes diffs off the main thread, one request at a time per worker. */
export interface FileDiffComputer {
  compute: (request: FileDiffRequest) => Promise<FileDiffMetadata>;
  dispose: () => void;
}

type WorkerFactory = () => Worker;

function defaultWorkerFactory(): Worker {
  return new Worker(new URL("./fileDiffWorker.ts", import.meta.url), { type: "module" });
}

/** How long a worker may take to start before the page diffs the files itself. */
export const FILE_DIFF_WORKER_STARTUP_MS = 2_000;
/** After this many failed starts, the page diffs every file for as long as the review is open. */
const MAX_WORKER_FAILURES = 3;

/** Diff on the page, yielding first so a burst of files doesn't block a frame. */
function computeOnPage(request: FileDiffRequest): Promise<FileDiffMetadata> {
  return new Promise((resolve, reject) => {
    setTimeout(() => {
      try {
        resolve(computeFileDiff(request));
      } catch (error) {
        reject(error instanceof Error ? error : new Error(String(error)));
      }
    }, 0);
  });
}

/**
 * A computer backed by one worker, or the page when `Worker` is missing. A worker that can't
 * start, says nothing in time or crashes hands its files to the page; another is tried behind it.
 */
export function createFileDiffComputer(
  createWorker: WorkerFactory | null = typeof Worker === "undefined" ? null : defaultWorkerFactory,
  startupMs: number = FILE_DIFF_WORKER_STARTUP_MS,
): FileDiffComputer {
  if (!createWorker) {
    return {
      compute: async (request) => computeFileDiff(request),
      dispose: () => {},
    };
  }
  let worker: Worker | null = null;
  let started = false;
  let startTimer: ReturnType<typeof setTimeout> | undefined;
  let failures = 0;
  let nextId = 0;
  let disposed = false;
  const pending = new Map<
    number,
    {
      request: FileDiffRequest;
      resolve: (fileDiff: FileDiffMetadata) => void;
      reject: (error: Error) => void;
    }
  >();
  const stopWorker = () => {
    clearTimeout(startTimer);
    worker?.terminate();
    worker = null;
    started = false;
  };
  const giveUp = () => {
    stopWorker();
    failures += 1;
    const waiting = [...pending.values()];
    pending.clear();
    for (const { request, resolve, reject } of waiting) {
      computeOnPage(request).then(resolve, reject);
    }
  };
  const startWorker = () => {
    if (worker || failures >= MAX_WORKER_FAILURES) return;
    let next: Worker;
    try {
      next = createWorker();
    } catch {
      giveUp();
      return;
    }
    worker = next;
    startTimer = setTimeout(() => {
      if (worker === next && !started) giveUp();
    }, startupMs);
    next.onmessage = ({ data }: MessageEvent<FileDiffWorkerResponse>) => {
      if (worker !== next) return;
      // Anything it says means it runs, so a long diff is left to finish.
      started = true;
      clearTimeout(startTimer);
      if ("started" in data) return;
      const entry = pending.get(data.id);
      if (!entry) return;
      pending.delete(data.id);
      if ("error" in data) entry.reject(new Error(data.error));
      else entry.resolve(data.fileDiff);
    };
    next.onerror = () => {
      if (worker === next) giveUp();
    };
  };
  return {
    compute(request) {
      if (disposed) return Promise.reject(new Error("The diff review closed."));
      startWorker();
      // After a failure the page works until a later worker says it runs, so no file waits again.
      if (!worker || (failures > 0 && !started)) return computeOnPage(request);
      const target = worker;
      const id = nextId++;
      return new Promise<FileDiffMetadata>((resolve, reject) => {
        pending.set(id, { request, resolve, reject });
        try {
          target.postMessage({ id, request } satisfies FileDiffWorkerRequest);
        } catch {
          giveUp();
        }
      });
    },
    dispose() {
      disposed = true;
      stopWorker();
      for (const { reject } of pending.values()) reject(new Error("The diff review closed."));
      pending.clear();
    },
  };
}
