import { authenticatedFetch } from "./identity";
import { createStoredChoicePreference } from "./storedChoicePreference";

export type ZofTestKind = "website" | "mobile" | "desktop" | "security" | "agent" | "code";

export interface ZofTest {
  kind: ZofTestKind;
  title: string;
  description: string;
  /** What the test checks, in two plain sentences, for the card's "Learn more". */
  details: string;
  /** The Zof Console page that starts this test, relative to the console origin. */
  consolePath: string;
}

export const ZOF_TESTS: readonly ZofTest[] = [
  {
    kind: "website",
    title: "Test my checkout flow",
    description: "Zof clicks through it like a real customer and shows what broke.",
    details:
      "Zof opens your site in a real browser and buys something the way a customer would. It checks that every step works and shows you where it got stuck.",
    consolePath: "/routines/new",
  },
  {
    kind: "mobile",
    title: "Test my Android app",
    description: "Zof taps through your flows and records every failure.",
    details:
      "Zof opens your app on an Android device and goes through the screens your customers use. It checks for crashes and steps that don’t work, and shows you what it saw.",
    consolePath: "/mobile-tests",
  },
  {
    kind: "desktop",
    title: "Try my app on a clean machine",
    description: "Install it on fresh Windows or Linux and see if it really works.",
    details:
      "Zof installs your app on a computer that has never had it before. It checks that the app installs, opens and does its main job without anything from your own machine.",
    consolePath: "/routines/new?target=desktop",
  },
  {
    kind: "security",
    title: "Find my security holes",
    description: "A safe attack on your own site, with proof for every issue.",
    details:
      "Zof looks for ways a stranger could get into your site or see data they shouldn’t. It only tests sites you own, and shows how it got in so you can fix it.",
    consolePath: "/security/assessments/new",
  },
  {
    kind: "agent",
    title: "Red-team my AI agent",
    description: "See what it says when someone tries to trick it.",
    details:
      "Zof talks to your agent the way someone with bad intentions would. It checks whether the agent gives away private information, breaks its rules or does something harmful.",
    consolePath: "/agent-testing/red-team/new",
  },
  {
    kind: "code",
    title: "Check this pull request",
    description: "Smoke, accessibility and load checks before you merge.",
    details:
      "Zof runs the change and checks that the main pages still work. It also checks that people with disabilities can use them, and that they stay fast with many visitors.",
    consolePath: "/run/new",
  },
];

/** The console page for a test, or null when the server has no console origin configured. */
export function zofTestUrl(test: ZofTest, consoleOrigin: string | null | undefined): string | null {
  if (!consoleOrigin) return null;
  try {
    return new URL(test.consolePath, consoleOrigin).href;
  } catch {
    return null;
  }
}

export interface ZofConnected {
  state: "connected";
  connected: true;
  companyName: string | null;
  consoleOrigin: string | null;
}

/** Every state but connected. `couldnt_check` means unknown: never shown as not connected. */
export type ZofNotConnectedState =
  "not_configured" | "not_connected" | "revoked" | "expired" | "couldnt_check";

export type ZofStatus =
  | ZofConnected
  | {
      state: ZofNotConnectedState;
      connected: false;
      /** Couldn't check only: seconds until Retry can ask the Control Plane again. */
      retryIn?: number;
      /** Not connected only: `credential_store_not_configured` means Connect can't work yet. */
      reason?: string;
    };

const NOT_CONNECTED_STATES = new Set<string>([
  "not_configured",
  "not_connected",
  "revoked",
  "expired",
  "couldnt_check",
]);

const COULDNT_CHECK: ZofStatus = { state: "couldnt_check", connected: false };

/** A server from before `state` names only a reason; anything but the two refusals is unknown. */
function legacyState(reason: unknown): ZofNotConnectedState {
  if (reason === "workspace_not_bound") return "not_connected";
  if (reason === "not_configured") return "not_configured";
  return "couldnt_check";
}

/** `GET /v1/zof/status`; a failed or unreadable answer is couldn't check, never not connected. */
export async function fetchZofStatus(signal?: AbortSignal): Promise<ZofStatus> {
  try {
    const response = await authenticatedFetch("/v1/zof/status", { cache: "no-store", signal });
    if (!response.ok) return COULDNT_CHECK;
    const data: unknown = await response.json();
    if (typeof data !== "object" || data === null) return COULDNT_CHECK;
    const record = data as Record<string, unknown>;
    const state = record.state ?? (record.connected === true ? "connected" : undefined);
    if (state === "connected" && record.connected === true) {
      const text = (value: unknown) => (typeof value === "string" && value ? value : null);
      return {
        state: "connected",
        connected: true,
        companyName: text(record.company_name),
        consoleOrigin: text(record.console_origin),
      };
    }
    if (state === undefined) return { state: legacyState(record.reason), connected: false };
    if (state === "couldnt_check") {
      const retryIn = record.retry_in;
      return typeof retryIn === "number" && Number.isFinite(retryIn) && retryIn > 0
        ? { state, connected: false, retryIn }
        : COULDNT_CHECK;
    }
    if (typeof state === "string" && NOT_CONNECTED_STATES.has(state)) {
      const reason = typeof record.reason === "string" ? record.reason : undefined;
      return reason && state === "not_connected"
        ? { state: "not_connected", connected: false, reason }
        : { state: state as ZofNotConnectedState, connected: false };
    }
    return COULDNT_CHECK;
  } catch {
    return COULDNT_CHECK;
  }
}

/** The server can't save a Zof credential yet, so Connect would only fail. */
export const zofNeedsCredentialStore = (status: ZofStatus | undefined): boolean =>
  status?.connected === false && status.reason === "credential_store_not_configured";

export const ZOF_STATUS_QUERY_KEY = ["zof", "status"] as const;

export type ZofTestState = "ready" | "needs_setup" | "off" | "paused" | "coming_soon";

export interface ZofTestBadge {
  state: ZofTestState;
  label: string;
  /** A console-relative path the card opens instead of its usual page. */
  link: string | null;
}

export interface ZofTestAvailability {
  tests: Partial<Record<ZofTestKind, ZofTestBadge>>;
  /** Seconds until these badges are too old to show. */
  expiresIn: number;
  /** Whether the viewer linked their own Zof account; null when unknown. */
  actorStatus: "linked" | "not_linked" | null;
}

const PAUSED_LABELS: Record<string, string> = {
  credits: "Out of credits",
  cap: "Cap reached",
  overdue: "Payment overdue",
};

/** The badge copy for a state, or null for anything this version doesn't know. */
function badgeLabel(state: unknown, reason: unknown): string | null {
  switch (state) {
    case "ready":
      return "Ready";
    case "needs_setup":
      return "Set up first";
    case "off":
      return "Not turned on";
    case "coming_soon":
      return "Coming soon";
    case "paused":
      return typeof reason === "string" ? (PAUSED_LABELS[reason] ?? null) : null;
    default:
      return null;
  }
}

const KINDS = new Set<string>(ZOF_TESTS.map((test) => test.kind));
const NO_BADGES: ZofTestAvailability = { tests: {}, expiresIn: 0, actorStatus: null };

function badge(entry: unknown): ZofTestBadge | null {
  if (typeof entry !== "object" || entry === null) return null;
  const record = entry as Record<string, unknown>;
  const label = badgeLabel(record.state, record.reason);
  if (label === null) return null;
  const link = record.link;
  if (link !== null && link !== undefined) {
    if (typeof link !== "string" || !link.startsWith("/") || /^\/[/\\]/.test(link)) return null;
  }
  return {
    state: record.state as ZofTestState,
    label,
    link: typeof link === "string" ? link : null,
  };
}

/** `GET /v1/zof/test-availability`; any failure means no badges, never an error. */
export async function fetchZofTestAvailability(signal?: AbortSignal): Promise<ZofTestAvailability> {
  try {
    const response = await authenticatedFetch("/v1/zof/test-availability", {
      cache: "no-store",
      signal,
    });
    if (!response.ok) return NO_BADGES;
    const data: unknown = await response.json();
    if (typeof data !== "object" || data === null) return NO_BADGES;
    const record = data as Record<string, unknown>;
    const expiresIn = record.expires_in;
    const actor = record.actor_status;
    const actorStatus = actor === "linked" || actor === "not_linked" ? actor : null;
    if (typeof record.tests !== "object" || record.tests === null) return NO_BADGES;
    if (typeof expiresIn !== "number" || !(expiresIn > 0)) return { ...NO_BADGES, actorStatus };
    const tests: ZofTestAvailability["tests"] = {};
    for (const [kind, entry] of Object.entries(record.tests)) {
      const parsed = badge(entry);
      if (KINDS.has(kind) && parsed) tests[kind as ZofTestKind] = parsed;
    }
    return { tests, expiresIn: Math.min(expiresIn, 60), actorStatus };
  } catch {
    return NO_BADGES;
  }
}

export const ZOF_AVAILABILITY_QUERY_KEY = ["zof", "test-availability"] as const;

/** A badge's console page, only when it stays on the connected console's origin. */
export function zofBadgeUrl(link: string | null, consoleOrigin: string): string | null {
  if (!link) return null;
  try {
    const url = new URL(link, consoleOrigin);
    return url.origin === new URL(consoleOrigin).origin ? url.href : null;
  } catch {
    return null;
  }
}

export const ZOF_TESTS_HIDDEN_STORAGE_KEY = "zof-neutral:home-tests-hidden";

const hiddenPreference = createStoredChoicePreference(
  ZOF_TESTS_HIDDEN_STORAGE_KEY,
  ["false", "true"],
  "false",
);

export function useZofTestsHidden(): boolean {
  return hiddenPreference.use() === "true";
}

export function setZofTestsHidden(hidden: boolean): void {
  hiddenPreference.write(hidden ? "true" : "false");
}

export const ZOF_CONNECT_QUERY_KEY = ["zof", "connect"] as const;

/** An admin's open connect, waiting for approval in the Zof console. */
export interface ZofConnectPending {
  consoleUrl: string;
}

export type ZofConnectStart =
  | { ok: true; consoleUrl: string }
  /** `code` is the server's reason; `forbidden` means the viewer isn't an admin. */
  | { ok: false; code: string };

function consoleLink(value: unknown): string | null {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch {
    return null;
  }
}

async function postConnect(path: string): Promise<Response> {
  return authenticatedFetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
}

/** `POST /v1/zof/connect`: the console page where an admin approves this workspace. */
export async function startZofConnect(path = "/v1/zof/connect"): Promise<ZofConnectStart> {
  try {
    const response = await postConnect(path);
    const data: unknown = await response.json().catch(() => null);
    const record =
      typeof data === "object" && data !== null ? (data as Record<string, unknown>) : {};
    if (response.status === 403) return { ok: false, code: "forbidden" };
    const consoleUrl = response.ok ? consoleLink(record.console_url) : null;
    if (consoleUrl) return { ok: true, consoleUrl };
    return { ok: false, code: typeof record.code === "string" ? record.code : "couldnt_connect" };
  } catch {
    return { ok: false, code: "couldnt_connect" };
  }
}

/** Sends this tab to the console's approval page; it comes back here with the result. */
export function openZofConsole(url: string): void {
  window.location.assign(url);
}

/** `GET /v1/zof/connect`; anything but a clear pending answer means nothing is waiting. */
export async function fetchZofConnectPending(
  signal?: AbortSignal,
): Promise<ZofConnectPending | null> {
  try {
    const response = await authenticatedFetch("/v1/zof/connect", { cache: "no-store", signal });
    if (!response.ok) return null;
    const data: unknown = await response.json();
    if (typeof data !== "object" || data === null) return null;
    const record = data as Record<string, unknown>;
    const consoleUrl = consoleLink(record.console_url);
    return record.pending === true && consoleUrl ? { consoleUrl } : null;
  } catch {
    return null;
  }
}

/** `POST /v1/zof/connect/cancel`. */
export async function cancelZofConnect(): Promise<void> {
  try {
    await postConnect("/v1/zof/connect/cancel");
  } catch {
    // Nothing to undo here: the server forgets an open connect after 10 minutes anyway.
  }
}

export type ZofConnectResult = "connected" | "couldnt_connect";

export const ZOF_CONNECT_RESULT_PARAM = "zof_connect";

/** The result the connect callback put in the address, or null. */
export function readZofConnectResult(search: string): ZofConnectResult | null {
  const value = new URLSearchParams(search).get(ZOF_CONNECT_RESULT_PARAM);
  if (value === "connected" || value === "couldnt_connect") return value;
  return value === null ? null : "couldnt_connect";
}

/** `POST /v1/zof/link`: the console page where the viewer links their own Zof account. */
export function startZofLink(): Promise<ZofConnectStart> {
  return startZofConnect("/v1/zof/link");
}

export type ZofLinkResult = "linked" | "couldnt_link";

export const ZOF_LINK_RESULT_PARAM = "zof_link";

/** The result the link callback put in the address, or null. */
export function readZofLinkResult(search: string): ZofLinkResult | null {
  const value = new URLSearchParams(search).get(ZOF_LINK_RESULT_PARAM);
  if (value === "linked" || value === "couldnt_link") return value;
  return value === null ? null : "couldnt_link";
}
