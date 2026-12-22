// Starting a Zof test from Neutral and reading it back: `/v1/zof/runs` (server `routes/zof_runs.py`).
// The server holds the person's Zof token; the browser only sees answers and console links.
import { authenticatedFetch } from "@/lib/identity";

export type ZofRunKind = "routine" | "desktop" | "mobile";
export type ZofRunReadKind = "routine" | "mobile";

export interface ZofRunRequest {
  kind: ZofRunKind;
  routine_id?: string;
  name?: string;
  app?: string;
  platform?: "windows" | "linux";
  plan?: string;
  build?: string;
  goals?: string[];
  /** The website card's: the server refuses a routine Zof says tests a desktop app. */
  target?: "web";
  /** The person's yes to the plan they were shown. */
  confirmation?: string;
  /** Only show what would run; the server never starts it. */
  show_only?: boolean;
}

export interface ZofRunChoice {
  value: string;
  label: string;
  description: string | null;
}

export interface ZofRunMissing {
  code: string;
  detail: string;
  fixUrl: string | null;
}

export type ZofRunOutcome =
  | "started"
  | "needs_choice"
  | "needs_confirmation"
  | "needs_approval"
  | "refused"
  | "link_zof_account"
  | "not_connected"
  | "paused";

export interface ZofRunAnswer {
  outcome: ZofRunOutcome;
  message: string;
  runId: string | null;
  runKind: ZofRunReadKind | null;
  label: string | null;
  watchUrl: string | null;
  choiceField: string | null;
  choices: ZofRunChoice[];
  missing: ZofRunMissing[];
  plan: { label: string; value: string }[];
  planUrl: string | null;
  /** Zof cut the plan to fit; the whole of it is at `planUrl`. */
  planShortened: boolean;
  confirmation: string | null;
}

export interface ZofRunResult {
  /** `unknown` is any ending that is neither, such as a run that never started. */
  state: "running" | "passed" | "failed" | "unknown";
  /** Zof's own word for how it ended; null from an older server. */
  statusWord: string | null;
  summary: string;
  steps: { passed: number; total: number } | null;
  reportUrl: string | null;
  failures: string[];
  more: string | null;
  /** It reached its end with a person's help, which Zof doesn't count as a pass. */
  helped: boolean;
  code: string | null;
}

export interface ZofRoutine {
  id: string;
  name: string;
  site: string;
  environment: string | null;
  lastResult: string | null;
  paused: boolean;
  /** It has saved steps; one without can still start from its plan. */
  canRun: boolean;
  /** null when Zof doesn't say whether it tests a website or a desktop app. */
  target: "web" | "desktop" | null;
}

export interface ZofRoutineList {
  routines: ZofRoutine[];
  truncated: boolean;
}

const OUTCOMES = new Set<string>([
  "started",
  "needs_choice",
  "needs_confirmation",
  "needs_approval",
  "refused",
  "link_zof_account",
  "not_connected",
  "paused",
]);
const PAUSED: ZofRunAnswer = answerOf(
  "paused",
  "Zof didn’t answer. Nothing started; try again shortly.",
);
const CHOICE_FIELDS = new Set(["routine_id", "name", "app", "platform", "plan", "build"]);

function answerOf(outcome: ZofRunOutcome, message: string): ZofRunAnswer {
  return {
    outcome,
    message,
    runId: null,
    runKind: null,
    label: null,
    watchUrl: null,
    choiceField: null,
    choices: [],
    missing: [],
    plan: [],
    planUrl: null,
    planShortened: false,
    confirmation: null,
  };
}

const str = (value: unknown): string | null =>
  typeof value === "string" && value.length > 0 ? value : null;

/** Only an https (or local http) link is kept; anything else is dropped, never shown. */
export function safeLink(value: unknown): string | null {
  const text = str(value);
  if (!text) return null;
  try {
    const url = new URL(text);
    const local = url.hostname === "localhost" || url.hostname === "127.0.0.1";
    return url.protocol === "https:" || (local && url.protocol === "http:") ? url.href : null;
  } catch {
    return null;
  }
}

/** The server's answer, read strictly; anything unexpected is "paused", never "started". */
export function readZofRunAnswer(data: unknown): ZofRunAnswer {
  if (typeof data !== "object" || data === null) return PAUSED;
  const r = data as Record<string, unknown>;
  const outcome = str(r.outcome);
  const message = str(r.message);
  if (!outcome || !OUTCOMES.has(outcome) || !message) return PAUSED;
  const runId = str(r.run_id);
  const runKind = r.run_kind === "routine" || r.run_kind === "mobile" ? r.run_kind : null;
  if (outcome === "started" && (!runId || !/^[A-Za-z0-9_-]{1,128}$/.test(runId))) return PAUSED;
  const choices = Array.isArray(r.choices)
    ? r.choices.flatMap((c): ZofRunChoice[] => {
        if (typeof c !== "object" || c === null) return [];
        const o = c as Record<string, unknown>;
        const value = str(o.value);
        return value
          ? [{ value, label: str(o.label) ?? value, description: str(o.description) }]
          : [];
      })
    : [];
  const missing = Array.isArray(r.missing)
    ? r.missing.flatMap((m): ZofRunMissing[] => {
        if (typeof m !== "object" || m === null) return [];
        const o = m as Record<string, unknown>;
        const detail = str(o.detail);
        return detail ? [{ code: str(o.code) ?? "", detail, fixUrl: safeLink(o.fix_url) }] : [];
      })
    : [];
  const rows: unknown[] = Array.isArray(r.plan) ? r.plan : [];
  const plan = rows.flatMap((fact) => {
    const o = (typeof fact === "object" && fact !== null ? fact : {}) as Record<string, unknown>;
    const label = str(o.label);
    const value = str(o.value);
    return label && value ? [{ label, value }] : [];
  });
  const confirmation = str(r.confirmation);
  // Nobody is asked to approve a plan they can only see part of.
  const whole = plan.length > 0 && plan.length === rows.length && confirmation !== null;
  if (outcome === "needs_confirmation" && !whole) return PAUSED;
  const field = str(r.choice_field);
  return {
    outcome: outcome as ZofRunOutcome,
    message,
    runId,
    runKind: outcome === "started" ? (runKind ?? "routine") : runKind,
    label: str(r.label),
    watchUrl: safeLink(r.watch_url),
    choiceField: field && CHOICE_FIELDS.has(field) ? field : null,
    choices: field && CHOICE_FIELDS.has(field) ? choices : [],
    missing,
    plan,
    planUrl: safeLink(r.plan_url),
    planShortened: r.plan_shortened === true,
    confirmation,
  };
}

export function readZofRunResult(data: unknown): ZofRunResult | null {
  if (typeof data !== "object" || data === null) return null;
  const r = data as Record<string, unknown>;
  const state = r.state;
  if (state !== "running" && state !== "passed" && state !== "failed" && state !== "unknown")
    return null;
  return {
    state,
    statusWord: str(r.status_word),
    summary: str(r.summary) ?? "",
    steps: readSteps(r.steps),
    reportUrl: safeLink(r.report_url),
    failures: Array.isArray(r.failures) ? r.failures.filter((f): f is string => !!str(f)) : [],
    more: str(r.more),
    helped: r.helped === true,
    code: str(r.code),
  };
}

function readSteps(value: unknown): ZofRunResult["steps"] {
  if (typeof value !== "object" || value === null) return null;
  const { passed, total } = value as Record<string, unknown>;
  return typeof passed === "number" && typeof total === "number" ? { passed, total } : null;
}

/** The server's routine list, or null for anything else (a refusal, or a list we can't read). */
export function readZofRoutines(data: unknown): ZofRoutineList | null {
  if (typeof data !== "object" || data === null) return null;
  const { routines, truncated } = data as Record<string, unknown>;
  if (!Array.isArray(routines)) return null;
  return {
    truncated: truncated === true,
    routines: routines.flatMap((row): ZofRoutine[] => {
      if (typeof row !== "object" || row === null) return [];
      const o = row as Record<string, unknown>;
      const id = str(o.routine_id);
      const name = str(o.name);
      const site = str(o.site);
      if (!id || !name || !site) return [];
      return [
        {
          id,
          name,
          site,
          environment: str(o.environment),
          lastResult: str(o.last_result),
          paused: o.paused === true,
          canRun: o.can_run === true,
          target: o.target === "web" || o.target === "desktop" ? o.target : null,
        },
      ];
    }),
  };
}

/** `GET /v1/zof/routines`: the routines to pick from, or null when they couldn't be read. */
export async function fetchZofRoutines(signal?: AbortSignal): Promise<ZofRoutineList | null> {
  try {
    const response = await authenticatedFetch("/v1/zof/routines", { cache: "no-store", signal });
    return response.ok ? readZofRoutines(await response.json()) : null;
  } catch {
    return null;
  }
}

/** The request with the person's pick for the console's question. */
export function withChoice(request: ZofRunRequest, field: string, value: string): ZofRunRequest {
  if (!CHOICE_FIELDS.has(field)) return request;
  // A picked id replaces the words that matched more than one.
  const next: ZofRunRequest = { ...request, [field]: value };
  if (field === "routine_id") delete next.name;
  return next;
}

/** `POST /v1/zof/runs`: start as the signed-in person, from the Tests page or a room. */
export async function startZofRun(
  request: ZofRunRequest,
  sessionId: string | null = null,
): Promise<ZofRunAnswer> {
  try {
    const response = await authenticatedFetch("/v1/zof/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      cache: "no-store",
      body: JSON.stringify(sessionId ? { request, session_id: sessionId } : { request }),
    });
    const data: unknown = await response.json().catch(() => null);
    if (response.status === 403 && data && typeof data === "object")
      return readZofRunAnswer({ ...(data as object), outcome: "refused" });
    if (!response.ok) return PAUSED;
    return readZofRunAnswer(data);
  } catch {
    return PAUSED;
  }
}

/** `GET /v1/zof/runs/{id}`: the run's state, or null when it couldn't be read this time. */
export async function readZofRun(
  runId: string,
  kind: ZofRunReadKind,
  sessionId: string | null = null,
  signal?: AbortSignal,
): Promise<ZofRunResult | ZofRunAnswer | null> {
  const query = new URLSearchParams({ kind });
  if (sessionId) query.set("session_id", sessionId);
  try {
    const response = await authenticatedFetch(
      `/v1/zof/runs/${encodeURIComponent(runId)}?${query.toString()}`,
      { cache: "no-store", signal },
    );
    if (!response.ok) return null;
    const data: unknown = await response.json();
    return readZofRunResult(data) ?? readZofRunAnswer(data);
  } catch {
    return null;
  }
}

/** A room's run receipt, request card or result, written only by the server (`zof.test_run`). */
export type ZofRoomRun =
  | {
      kind: "run";
      runId: string;
      runKind: ZofRunReadKind;
      label: string | null;
      askedBy: string | null;
      watchUrl: string | null;
      /** The request whose plan this run confirmed. */
      request: ZofRunRequest | null;
    }
  /** A plan waiting for its asker. The room never holds the plan: their page asks Zof for it. */
  | { kind: "plan"; askedBy: string | null; request: ZofRunRequest | null }
  | { kind: "request"; answer: ZofRunAnswer; askedBy: string | null; request: ZofRunRequest | null }
  | { kind: "result"; runId: string; result: ZofRunResult };

function readRequest(value: unknown): ZofRunRequest | null {
  if (typeof value !== "object" || value === null) return null;
  const r = value as Record<string, unknown>;
  if (r.kind !== "routine" && r.kind !== "desktop" && r.kind !== "mobile") return null;
  const out: ZofRunRequest = { kind: r.kind };
  for (const key of ["routine_id", "name", "app", "plan", "build"] as const) {
    const v = str(r[key]);
    if (v) out[key] = v;
  }
  if (r.platform === "windows" || r.platform === "linux") out.platform = r.platform;
  if (r.target === "web") out.target = "web";
  if (Array.isArray(r.goals)) out.goals = r.goals.filter((g): g is string => !!str(g));
  return out;
}

export function zofRoomRunItem(item: Record<string, unknown>): ZofRoomRun | null {
  if (item.type !== "resource_event" || item.event_type !== "zof.test_run") return null;
  const resource = item.resource;
  if (typeof resource !== "object" || resource === null) return null;
  const r = resource as Record<string, unknown>;
  const runId = str(r.run_id);
  if (item.resource_type === "zof_test_run" && runId && runId === item.resource_id) {
    const runKind = r.run_kind === "mobile" ? "mobile" : "routine";
    return {
      kind: "run",
      runId,
      runKind,
      label: str(r.label),
      askedBy: str(r.asked_by),
      watchUrl: safeLink(r.watch_url),
      request: readRequest(r.request),
    };
  }
  if (item.resource_type === "zof_test_result" && runId) {
    const result = readZofRunResult(r);
    return result ? { kind: "result", runId, result } : null;
  }
  if (item.resource_type === "zof_test_request") {
    if (r.outcome === "needs_confirmation")
      return { kind: "plan", askedBy: str(r.asked_by), request: readRequest(r.request) };
    const answer = readZofRunAnswer(r);
    return answer.outcome === "paused"
      ? null
      : { kind: "request", answer, askedBy: str(r.asked_by), request: readRequest(r.request) };
  }
  return null;
}
