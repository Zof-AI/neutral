import { authenticatedFetch } from "./identity";

// The live view loop, as in the Zof Console: take a lease, renew it, read one frame at a time
// with If-None-Match, and end the lease on stop. Frames live only in one object URL on screen.

export type ZofLiveKind =
  | "connecting"
  | "live"
  | "starting"
  | "paused"
  | "hidden"
  | "unsteady"
  | "busy"
  | "ended"
  | "link"
  | "viewOnly"
  | "denied"
  | "off";

export interface ZofLiveState {
  kind: ZofLiveKind;
  frameUrl: string | null;
  /** The server's words for a refusal it gave a reason for; null shows the kind's own words. */
  note?: string | null;
}

export interface ZofLiveDeps {
  fetch: (url: string, init: RequestInit) => Promise<Response>;
  createUrl: (blob: Blob) => string;
  revokeUrl: (url: string) => void;
  /** The rendered width in device pixels, for the frame size; null when not known. */
  width?: () => number | null;
}

export const ZOF_LIVE_IDLE: ZofLiveState = { kind: "connecting", frameUrl: null };
const WIDTHS = [640, 960, 1280] as const;
const DEFAULT_RETRY_MS = 2_000;
/** Paused answers in a row wait longer each time, up to this. */
const MAX_BACKOFF_MS = 30_000;
/** Answers that end the loop: nothing changes by asking again. */
const FINAL = new Set<ZofLiveKind>(["ended", "link", "viewOnly", "denied", "off"]);
/** Answers that must not keep an older frame on screen. */
const CLEARS = new Set<ZofLiveKind>(["hidden", "unsteady", "ended"]);

const CODES: Readonly<Record<string, ZofLiveKind>> = {
  live_off: "off",
  link_zof_account: "link",
  view_only: "viewOnly",
  session_ended: "ended",
  live_starting: "starting",
  live_hidden: "hidden",
  live_unsteady: "unsteady",
  live_busy: "busy",
  forbidden: "denied",
  not_found: "denied",
  agents_cannot_watch: "denied",
};

export function widthBucket(px: number | null | undefined): number | null {
  if (typeof px !== "number" || !Number.isFinite(px) || px <= 0) return null;
  return WIDTHS.find((w) => px <= w) ?? 1280;
}

export function zofLiveUrls(runId: string, sessionId: string | null) {
  const base = `/v1/zof/runs/${encodeURIComponent(runId)}/live`;
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  return { lease: base + query, frame: `${base}/frame${query}` };
}

async function errorKind(
  res: Response,
): Promise<{ kind: ZofLiveKind | "lease"; retryMs: number; note: string | null }> {
  const seconds = Number(res.headers.get("retry-after"));
  const retryMs =
    Number.isInteger(seconds) && seconds > 0 && seconds <= 60 ? seconds * 1000 : DEFAULT_RETRY_MS;
  let code = "";
  let note: string | null = null;
  try {
    const body: unknown = await res.json();
    if (body && typeof body === "object") {
      const { error, message, reason } = body as {
        error?: unknown;
        message?: unknown;
        reason?: unknown;
      };
      if (typeof error === "string") code = error;
      // Only Neutral's own membership answers carry a reason; their words say what to do.
      if (typeof reason === "string" && typeof message === "string") note = message;
    }
  } catch {
    // No body we can read: paused.
  }
  if (code === "lease_required") return { kind: "lease", retryMs: 0, note: null };
  const kind = CODES[code] ?? "paused";
  return { kind, retryMs, note: kind === "denied" || kind === "link" ? note : null };
}

export class ZofLiveSession {
  private state: ZofLiveState = ZOF_LIVE_IDLE;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private renewTimer: ReturnType<typeof setInterval> | null = null;
  private etag: string | null = null;
  private running = false;
  private generation = 0;
  private failures = 0;
  private readonly urls: { lease: string; frame: string };
  private readonly onState: (state: ZofLiveState) => void;
  private readonly deps: ZofLiveDeps;

  constructor(
    runId: string,
    sessionId: string | null,
    onState: (state: ZofLiveState) => void,
    deps: ZofLiveDeps = zofBrowserDeps(),
  ) {
    this.urls = zofLiveUrls(runId, sessionId);
    this.onState = onState;
    this.deps = deps;
  }

  start(): void {
    if (this.running) return;
    this.running = true;
    const generation = ++this.generation;
    void this.lease(generation);
  }

  stop(): void {
    if (!this.running) return;
    this.running = false;
    this.generation++;
    this.clearTimers();
    // The lease lapses by itself in seconds; this only frees it sooner.
    void this.deps
      .fetch(this.urls.lease, { method: "DELETE", keepalive: true })
      .catch(() => undefined);
  }

  dispose(): void {
    this.stop();
    this.setFrame(null);
  }

  private clearTimers(): void {
    if (this.timer) clearTimeout(this.timer);
    if (this.renewTimer) clearInterval(this.renewTimer);
    this.timer = null;
    this.renewTimer = null;
  }

  private emit(kind: ZofLiveKind, note: string | null = null): void {
    if (CLEARS.has(kind)) this.setFrame(null);
    this.state = { ...this.state, kind, note };
    this.onState(this.state);
  }

  private setFrame(url: string | null): void {
    if (this.state.frameUrl && this.state.frameUrl !== url)
      this.deps.revokeUrl(this.state.frameUrl);
    this.state = { ...this.state, frameUrl: url };
  }

  /** The wait before trying again after a pause: doubles with each one in a row. */
  private backoff(retryMs: number): number {
    const ms = Math.min(retryMs * 2 ** this.failures, MAX_BACKOFF_MS);
    this.failures++;
    return ms;
  }

  private later(generation: number, ms: number, next: () => Promise<void>): void {
    if (generation !== this.generation) return;
    this.timer = setTimeout(() => void next(), ms);
  }

  private async answerError(
    generation: number,
    res: Response,
    retry: () => Promise<void>,
  ): Promise<void> {
    const { kind, retryMs, note } = await errorKind(res);
    if (generation !== this.generation) return;
    if (kind === "lease") {
      this.later(generation, 1_000, () => this.lease(generation));
      return;
    }
    this.emit(kind, note);
    if (FINAL.has(kind)) {
      this.running = false;
      this.clearTimers();
      return;
    }
    this.later(generation, kind === "paused" ? this.backoff(retryMs) : retryMs, retry);
  }

  private async lease(generation: number): Promise<void> {
    const width = widthBucket(this.deps.width?.() ?? null);
    let res: Response;
    try {
      res = await this.deps.fetch(this.urls.lease, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(width ? { width } : {}),
      });
    } catch {
      if (generation !== this.generation) return;
      this.emit("paused");
      this.later(generation, this.backoff(DEFAULT_RETRY_MS), () => this.lease(generation));
      return;
    }
    if (generation !== this.generation) return;
    if (!res.ok) return this.answerError(generation, res, () => this.lease(generation));
    let renewEveryS = 5;
    let fps = 1;
    try {
      const body = (await res.json()) as { renewEveryS?: unknown; fps?: unknown };
      if (typeof body.renewEveryS === "number" && body.renewEveryS > 0)
        renewEveryS = body.renewEveryS;
      if (typeof body.fps === "number" && body.fps > 0 && body.fps <= 10) fps = body.fps;
    } catch {
      // The defaults stand.
    }
    if (generation !== this.generation) return;
    if (this.renewTimer) clearInterval(this.renewTimer);
    this.renewTimer = setInterval(() => {
      void this.deps
        .fetch(this.urls.lease, {
          method: "PUT",
          headers: { "content-type": "application/json" },
          body: "{}",
        })
        .catch(() => undefined);
    }, renewEveryS * 1000);
    void this.frame(generation, Math.round(1000 / fps));
  }

  private async frame(generation: number, everyMs: number): Promise<void> {
    const again = () => this.frame(generation, everyMs);
    let res: Response;
    try {
      res = await this.deps.fetch(this.urls.frame, {
        method: "GET",
        headers: this.etag ? { "if-none-match": this.etag } : {},
        cache: "no-store",
      });
    } catch {
      if (generation !== this.generation) return;
      this.emit("paused");
      this.later(generation, this.backoff(DEFAULT_RETRY_MS), again);
      return;
    }
    if (generation !== this.generation) return;
    if (res.status === 304) {
      this.failures = 0;
      if (this.state.kind !== "live") this.emit("live");
      this.later(generation, everyMs, again);
      return;
    }
    if (res.status === 200 && res.headers.get("content-type")?.startsWith("image/jpeg")) {
      const blob = await res.blob();
      if (generation !== this.generation) return;
      this.etag = res.headers.get("etag");
      this.failures = 0;
      this.setFrame(this.deps.createUrl(blob));
      this.emit("live");
      this.later(generation, everyMs, again);
      return;
    }
    return this.answerError(generation, res, again);
  }
}

export function zofBrowserDeps(): ZofLiveDeps {
  return {
    fetch: (url, init) => authenticatedFetch(url, init),
    createUrl: (blob) => URL.createObjectURL(blob),
    revokeUrl: (url) => URL.revokeObjectURL(url),
  };
}
