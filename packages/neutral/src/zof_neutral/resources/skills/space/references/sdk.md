# Space SDK reference

Read this before writing a page's script. `window.zofNeutral` is defined before the page's scripts run;
`await window.zofNeutral.connect()` resolves to the client, and repeated calls share one. Every promise
rejects with a `ZofNeutralError`: check `window.zofNeutral.isZofNeutralError(error)`, then read `error.code`.

The declarations below are the public types in `apps/web/src/spaces/sdk/zofNeutralSdkTypes.ts`, without their
comments. A test keeps them identical to that file, so this reference changes with the SDK. Pages are
plain JavaScript; the types show the signatures.

## Declarations
### Records and collections

```ts
export type JsonValue =
  null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };

export interface ZofNeutralDocument<T extends JsonValue = JsonValue> {
  id: string;
  value: T;
  version: string;
  createdAt: string;
  updatedAt: string;
  createdBy: string;
  updatedBy: string;
}

export interface ZofNeutralDeletedDocument {
  id: string;
  version: string;
  deleted: true;
}

export interface ZofNeutralListPage<T extends JsonValue = JsonValue> {
  items: ZofNeutralDocument<T>[];
  nextCursor: string | null;
}

export interface ZofNeutralCallOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
}

export interface ZofNeutralMutationOptions extends ZofNeutralCallOptions {
  idempotencyKey?: string;
}

export interface ZofNeutralCreateOptions extends ZofNeutralMutationOptions {
  id?: string;
}

export interface ZofNeutralConditionalOptions extends ZofNeutralMutationOptions {
  ifVersion: string;
}

export type ZofNeutralWatchStatus = "loading" | "live" | "reconnecting" | "stale";

export interface ZofNeutralWatchSnapshot<T extends JsonValue = JsonValue> {
  status: ZofNeutralWatchStatus;
  items: ZofNeutralDocument<T>[];
  nextCursor: string | null;
  updatedAt: string | null;
  error: ZofNeutralError | null;
  cached?: boolean;
}

export interface ZofNeutralWatchOptions {
  intervalMs?: number;
  limit?: number;
}

export interface ZofNeutralDisposable {
  dispose: () => void;
}

export interface ZofNeutralCollection<T extends JsonValue = JsonValue> {
  readonly name: string;
  get: (id: string, options?: ZofNeutralCallOptions) => Promise<ZofNeutralDocument<T> | null>;
  list: (
    page?: { limit?: number; cursor?: string | null },
    options?: ZofNeutralCallOptions,
  ) => Promise<ZofNeutralListPage<T>>;
  create: (value: T, options?: ZofNeutralCreateOptions) => Promise<ZofNeutralDocument<T>>;
  replace: (
    id: string,
    value: T,
    options: ZofNeutralConditionalOptions,
  ) => Promise<ZofNeutralDocument<T>>;
  delete: (id: string, options: ZofNeutralConditionalOptions) => Promise<ZofNeutralDeletedDocument>;
  watch: (
    listener: (snapshot: ZofNeutralWatchSnapshot<T>) => void,
    options?: ZofNeutralWatchOptions,
  ) => ZofNeutralDisposable;
}
```
### Context, sessions and navigation

```ts
export interface ZofNeutralClientContext {
  app: { id: string; name: string };
  revisionId: string;
  viewer: { id: string; displayName: string | null };
  permissions: { writeData: boolean; writeOwnData?: boolean; publish: boolean };
  preview: boolean;
}

export type ZofNeutralPendingInput = Readonly<SpacePendingInputItem>;

export type ZofNeutralSessionItem = Readonly<SpaceViewerSession>;

export interface ZofNeutralSessionListPage {
  items: ZofNeutralSessionItem[];
  nextCursor: string | null;
}

export interface ZofNeutralPendingInputChipOptions {
  label?: string;
  alwaysShow?: boolean;
  onError?: (error: ZofNeutralError) => void;
  onClose?: (result: { answered: boolean }) => void;
}

export interface ZofNeutralSessions {
  readonly canList: boolean;
  list: (
    params?: { limit?: number; after?: string },
    options?: ZofNeutralCallOptions,
  ) => Promise<ZofNeutralSessionListPage>;
  pendingInput: (options?: ZofNeutralCallOptions) => Promise<{ items: ZofNeutralPendingInput[] }>;
  onPendingInputChange: (
    listener: (
      items: readonly ZofNeutralPendingInput[],
      change: { readonly answeredSessionIds: readonly string[] },
    ) => void,
    onError?: (error: ZofNeutralError) => void,
  ) => () => void;
  showPendingInput: (
    sessionId: string,
    options: { anchor: Element } & ZofNeutralCallOptions,
  ) => Promise<{ answered: boolean }>;
  pendingInputChip: (
    sessionId: string,
    options?: ZofNeutralPendingInputChipOptions,
  ) => HTMLButtonElement;
}

export type ZofNeutralNavigationDisplay = SpaceNavigationDisplay;

export interface ZofNeutralNavigation {
  newSession: (
    params?: { prompt?: string; display?: ZofNeutralNavigationDisplay },
    options?: ZofNeutralCallOptions,
  ) => Promise<{ opened: true }>;
  openSession: (
    sessionId: string,
    options?: ZofNeutralCallOptions & { display?: ZofNeutralNavigationDisplay },
  ) => Promise<{ opened: true }>;
  newAutomation: (
    params: { name: string; prompt: string; schedule?: string; display?: "tab" | "page" },
    options?: ZofNeutralCallOptions,
  ) => Promise<{ opened: true }>;
  openUrl: (url: string, options?: ZofNeutralCallOptions) => Promise<{ opened: true }>;
}
```
### Actions

```ts
type ZofNeutralWatchListener = (snapshot: ZofNeutralActionWatchSnapshot) => void;

export interface ZofNeutralActionReceipt {
  actionId: string;
  id: string;
  delivery: "sent" | "starting" | "merged";
  watch: (
    listener: (snapshot: ZofNeutralActionWatchSnapshot) => void,
    options?: { intervalMs?: number },
  ) => ZofNeutralActionWatch;
}

export interface ZofNeutralActionProgress {
  id: string;
  status: string;
  reason: string | null;
  action: string | null;
  params: { [key: string]: JsonValue } | null;
  summary: string | null;
  sessionId: string | null;
  sessionIds: string[];
  requestedAt: string | null;
}

export interface ZofNeutralActionWatchSnapshot {
  status: ZofNeutralWatchStatus;
  items: ZofNeutralActionProgress[];
  action: ZofNeutralActionProgress | null;
  updatedAt: string | null;
  error: ZofNeutralError | null;
}

export interface ZofNeutralActionWatch extends ZofNeutralDisposable {
  refresh: () => void;
}

export interface ZofNeutralAgent {
  request: (
    action: string,
    params?: { [key: string]: JsonValue },
    options?: ZofNeutralMutationOptions,
  ) => Promise<ZofNeutralActionReceipt>;
  progress: (
    actionIds?: string[],
    options?: ZofNeutralCallOptions,
  ) => Promise<{ items: ZofNeutralActionProgress[] }>;
  watch: ZofNeutralWatch;
  starting: () => boolean;
  onStarting: (listener: (starting: boolean) => void) => () => void;
}

export interface ZofNeutralWatch {
  (
    listener: ZofNeutralWatchListener,
    options?: { actionIds?: string[]; actionId?: string; intervalMs?: number },
  ): ZofNeutralActionWatch;
  (actionId: string, listener: ZofNeutralWatchListener): ZofNeutralActionWatch;
  (listener: ZofNeutralWatchListener, actionId: string): ZofNeutralActionWatch;
  (receipt: ZofNeutralActionReceipt, listener: ZofNeutralWatchListener): ZofNeutralActionWatch;
}
```
### Client and errors

```ts
export type ZofNeutralRequirement = "write" | "own-write" | "action";

export interface ZofNeutralClient {
  readonly context: ZofNeutralClientContext;
  readonly capabilities: readonly SpaceCapability[];
  hasCapability: (capability: SpaceCapability) => boolean;
  can: (requirement: ZofNeutralRequirement) => boolean;
  data: {
    collection: <T extends JsonValue = JsonValue>(name: string) => ZofNeutralCollection<T>;
  };
  sessions: ZofNeutralSessions;
  navigation: ZofNeutralNavigation;
  agent: ZofNeutralAgent;
  ui: {
    readonly colorScheme: "light" | "dark";
    blockedReason: (requirement: ZofNeutralRequirement) => string | null;
  };
  dispose: () => void;
}

export interface ZofNeutralError extends Error {
  readonly name: "ZofNeutralError";
  readonly code: SpaceWireErrorCode;
  readonly retryable: boolean;
  readonly operationId?: string;
  readonly requestId?: string;
}

export interface ZofNeutralSdk {
  readonly version: 1;
  connect: (options?: { timeoutMs?: number }) => Promise<ZofNeutralClient>;
  isZofNeutralError: (error: unknown) => error is ZofNeutralError;
}
```

### Protocol types

The SDK imports these from the space protocol; they are declared here so the reference is complete.

```ts
export type SpaceCapability = "data.read" | "data.write" | "sessions.read";

export const SPACE_NAVIGATION_DISPLAYS = ["tab", "panel", "page"] as const;

export type SpaceNavigationDisplay = (typeof SPACE_NAVIGATION_DISPLAYS)[number];

export type SpacePendingInputKind = "question" | "permission" | "other";

export interface SpacePendingInputItem {
  sessionId: string;
  kind: SpacePendingInputKind;
  count: number;
  since: number;
}

export interface SpaceViewerSession {
  id: string;
  title: string;
  status: string;
  harness: string | null;
  agentName: string | null;
  createdAt: number | null;
  updatedAt: number | null;
  unread: boolean;
  needsInput: boolean;
  backgroundWork: boolean;
}

export type SpaceErrorCode =
  | "INVALID_ARGUMENT"
  | "NOT_FOUND"
  | "CONFLICT"
  | "PERMISSION_DENIED"
  | "UNAUTHENTICATED"
  | "UNSUPPORTED"
  | "UNAVAILABLE"
  | "DEADLINE_EXCEEDED"
  | "CANCELLED"
  | "RESOURCE_EXHAUSTED"
  | "REVISION_CHANGED"
  | "DATA_LOSS"
  | "CONSTRAINT_VIOLATION"
  | "DISPOSED"
  | "INTERNAL";

export type SpaceWireErrorCode = SpaceErrorCode | (string & Record<never, never>);
```

## Behaviour

- **Watching a collection.** `watch` re-reads the first page when its collection changes (checked every few
  seconds) and at least every 60 s. `intervalMs` (default 2000, at least 1000) is the polling cadence on hosts
  without change checks. It calls the listener with `loading`, then `live`. A `live` snapshot marked `cached: true` is the page an earlier
  load read: show it at once, and let the fresh read replace it. Do not create or change records because
  something is missing from it. After failed reads `status` is `reconnecting` or `stale`, and the last items stay.
  `watch` is not an async iterator.
- **Writes.** `replace` replaces the whole value, it does not merge. `ifVersion` is the record's `version`; a
  stale one fails with `CONFLICT`. Mutations are never `retryable`. To retry a write whose outcome is unknown
  (`DEADLINE_EXCEEDED`, or `UNAVAILABLE`), pass `idempotencyKey: error.operationId`: the server returns the
  original result instead of applying the change twice. A fresh key is used per call by default.
- **Requesting an action.** `agent.request(action, params)` asks the viewer's space session to carry out an action
  the revision declares. It needs a click inside the app and Can edit access (`PERMISSION_DENIED` otherwise). It
  resolves with a receipt: `delivery` is `sent`, `starting` (the viewer is starting their space session), or
  `merged` (the same action with the same params was still open, and `actionId` is that one). Retry an unknown
  outcome with `idempotencyKey: error.operationId`; the first receipt comes back even after the action finished.
- **Following actions.** `agent.progress(actionIds?)` reads up to 20 actions, or the viewer's 10 most recent when
  none are named. `agent.watch` polls progress (default `intervalMs` 3000) and calls its listener with each
  snapshot, starting with `loading`. Name the actions to follow in options (`{ actionIds: [...] }` or
  `{ actionId }`), or as an argument: `watch(actionId, listener)`, `watch(listener, actionId)` or
  `watch(receipt, listener)`. Without any, it follows the viewer's recent actions, so a reloaded space shows them
  again. Find an action by `id` in `items`; `action` is that item when exactly one action is watched.
- **Action statuses.** `pending`: requested, not delivered to the space session yet. `queued`: delivered, the
  session is busy or has not started. `running`. `needs_input`: a session doing the work waits for the viewer.
  `done`, `failed`, `cancelled`: how the agent reported it ended. `finished_unreported`: its sessions stopped
  without a report. `interrupted`: a session failed or went offline (`reason` says which). `not_found`. Keep a
  spinner only for `pending`, `queued`, `running` and `needs_input`; treat any other status as ended.
- **Session starting.** While the viewer's space session is being created, requests are refused with
  `UNAVAILABLE`, and the SDK holds clicks on controls marked `data-zof-neutral-requires="action"`. Show "Starting
  session…" while `agent.starting()` is true; `agent.onStarting(listener)` reports each change and returns an
  unsubscribe function.
- **Permissions.** `client.can(requirement)` and `client.ui.blockedReason(requirement)` tell the page what this
  viewer may do. `write` changes shared records. `own-write` changes only the viewer's own records of a per-viewer
  collection, which anyone who can view the space may do (`context.permissions.writeOwnData`). `action` runs a
  declared action. Controls marked `data-zof-neutral-requires` are disabled for people without that access, with the
  reason shown.
- **Sessions.** `client.sessions` needs the `sessions.read` capability: `canList` is false without it, and calls
  then fail with `UNSUPPORTED`. The first call asks the viewer to allow it. `onPendingInputChange` reports a failed
  start through its `onError`; nothing retries it, so call it again to retry. Its listener's second argument,
  `change.answeredSessionIds`, names the sessions the viewer answered since the last report; a session that only
  left the loaded window is not among them. Use `pendingInputChip(sessionId, options)`
  to render a clickable "Needs approval" / "Needs answer" chip that opens Zof Neutral's answer popover beside itself,
  rather than hand-rolling static badges.
- **Navigation.** Each navigation call must follow a click inside the app. `display` is `tab` (the default), `page`
  (this tab, with Back returning to the app), or `panel` (beside this app, for `newSession` and `openSession` only).
  `newSession`'s prompt is a draft the viewer reads before sending. `newAutomation` always opens the create dialog.
  `openUrl(url)` opens any external `https:` URL (without embedded credentials) in a new browser tab with
  `noopener,noreferrer`; non-`https:` schemes and relative URLs are refused.
- **Errors.** `error.code` is one of `SpaceWireErrorCode`: `CONFLICT`, `NOT_FOUND`, `PERMISSION_DENIED`,
  `INVALID_ARGUMENT`, `UNSUPPORTED`, `UNAVAILABLE`, `DEADLINE_EXCEEDED`, `REVISION_CHANGED` and others. Treat an
  unknown code as a generic failure. `REVISION_CHANGED` means a new version was published: reload the page. Keep
  `error.requestId` out of messages shown to people.
