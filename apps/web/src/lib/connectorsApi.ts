import { authenticatedFetch } from "./identity";

// The connector routes answer with hand-built JSON, so OpenAPI carries no shapes for them.
export type ToolRule = "allow" | "ask" | "block";
export type ToolRisk = "read" | "write" | "destructive";
export type SignIn = "none" | "api_key" | "bearer" | "oauth" | "github";

export interface ConnectorToolView {
  name: string;
  /** What it does, for people; absent from older servers. */
  title?: string | null;
  risk: ToolRisk | null;
  needs_review: boolean;
  workspace_rule: string | null;
  my_rule: string | null;
  effective_rule: ToolRule;
  reason: string;
}

export interface ConnectorHealth {
  status: "ok" | "error" | "unknown";
  last_ok_at: number | null;
  last_error_kind: string | null;
  tools_refreshed_at: number | null;
  tools_stale: boolean;
}

export interface ConnectorView {
  id: string;
  title: string;
  url: string;
  kind: "mcp" | "database";
  source: "template" | "custom" | "operator";
  sign_in: SignIn;
  template_id: string | null;
  template_version: number | null;
  shared_account: boolean;
  /** An admin must enter the provider's app before anyone can sign in. */
  needs_setup?: boolean;
  /** When the caller's connection token expires (epoch seconds); absent from older servers. */
  token_expires_at?: number | null;
  health: ConnectorHealth;
  tools: ConnectorToolView[];
  /** Sent to admins only: whether a key rides in the URL's query. */
  url_query_set?: boolean;
}

export interface UnreadableConnector {
  id: string;
  unreadable: true;
  reason: string;
  message: string;
}

export type ConnectorEntry = ConnectorView | UnreadableConnector;

/** How an admin makes this server's own app with a provider that registers none itself. */
export interface AppSetup {
  /** The provider's new-app page, with what it accepts already filled in. */
  app_url: string;
  steps: string[];
  /** Scopes or permissions to tick. */
  scopes: string[];
  requires_https: boolean;
}

export interface ConnectorTemplate {
  id: string;
  version: number;
  title: string;
  description: string;
  vendor: string;
  docs_url: string;
  sign_in: SignIn;
  verified: "probe" | "sign_in";
  needs_setup?: boolean;
  setup?: AppSetup | null;
  tools: { name: string; title?: string | null; risk: ToolRisk; default_rule: ToolRule }[];
}

/** What `POST /v1/connectors/check` found at a URL; nothing is saved. */
export interface ConnectorCheck {
  url: string;
  transport: "streamable_http" | "sse" | null;
  sign_in: SignIn;
  server_name: string | null;
  tools: { name: string; title: string | null; risk: ToolRisk | null; default_rule: ToolRule }[];
  tool_count: number;
}

export interface RefreshSummary {
  listed: number;
  new: string[];
  changed: string[];
  removed: string[];
}

/** A refusal from the server, carrying its reason code and the message to show. */
export class ConnectorsApiError extends Error {
  readonly status: number;
  readonly reason: string;
  readonly retryAfter: number | null;

  constructor(status: number, reason: string, message: string, retryAfter: number | null = null) {
    super(message);
    this.name = "ConnectorsApiError";
    this.status = status;
    this.reason = reason;
    this.retryAfter = retryAfter;
  }

  /** Retrying later can help: the server or the network was unavailable. */
  get retryable(): boolean {
    return this.status === 503 || this.status === 0;
  }
}

const RETRY_HINT = "Try again in a moment.";

function retryText(retryAfter: number | null): string {
  return retryAfter ? `Try again in ${retryAfter} seconds.` : RETRY_HINT;
}

async function connectorsRequest<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await authenticatedFetch(`/v1/connectors${path}`, init);
  } catch {
    throw new ConnectorsApiError(
      0,
      "network_error",
      `Could not reach the server. Check your connection. ${RETRY_HINT}`,
    );
  }
  if (response.ok) return (await response.json()) as T;
  const body: unknown = await response.json().catch(() => null);
  const record = body && typeof body === "object" ? (body as Record<string, unknown>) : {};
  const reason = typeof record.reason === "string" ? record.reason : `http_${response.status}`;
  const header = Number(response.headers.get("Retry-After"));
  const retryAfter = Number.isFinite(header) && header > 0 ? header : null;
  let message =
    typeof record.message === "string"
      ? record.message
      : typeof record.detail === "string"
        ? record.detail
        : fallbackMessage(response.status);
  if (response.status === 503 && !/try again/i.test(message)) {
    message = `${message} ${retryText(retryAfter)}`;
  }
  throw new ConnectorsApiError(response.status, reason, message, retryAfter);
}

function fallbackMessage(status: number): string {
  if (status === 401) return "Sign in again to manage connectors.";
  if (status === 403) return "Only workspace admins can change connectors.";
  if (status === 404) return "Connectors are not available on this server.";
  if (status >= 500) return `The server could not answer. ${RETRY_HINT}`;
  return "The request was refused. Check the details and try again.";
}

function jsonInit(method: string, body?: unknown): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  };
}

/** A connector failure as the page shows it: the server's own words, or a plain fallback. */
export function connectorErrorText(error: unknown): string {
  if (error instanceof ConnectorsApiError) return error.message;
  if (error instanceof Error && error.message) return error.message;
  return "Something went wrong. Try again in a moment.";
}

export function isUnreadable(entry: ConnectorEntry): entry is UnreadableConnector {
  return "unreadable" in entry && entry.unreadable === true;
}

export interface ConnectorList {
  data: ConnectorEntry[];
  /** Where a provider sends people back after sign-in; null when the server can't tell. */
  oauth_redirect_uri?: string | null;
}

export function listConnectors(): Promise<ConnectorList> {
  return connectorsRequest<ConnectorList>("");
}

export async function listTemplates(): Promise<ConnectorTemplate[]> {
  return (await connectorsRequest<{ data: ConnectorTemplate[] }>("/templates")).data;
}

export function createFromTemplate(templateId: string): Promise<ConnectorView> {
  return connectorsRequest("", jsonInit("POST", { template_id: templateId, reuse_existing: true }));
}

export function createFromUrl(input: {
  title: string;
  url: string;
  key?: string;
}): Promise<ConnectorView> {
  const body: Record<string, string> = { title: input.title.trim(), url: input.url.trim() };
  if (input.key) body.key = input.key;
  return connectorsRequest("", jsonInit("POST", body));
}

export function checkConnector(input: { url: string; key?: string }): Promise<ConnectorCheck> {
  const body: Record<string, string> = { url: input.url.trim() };
  if (input.key) body.key = input.key;
  return connectorsRequest("/check", jsonInit("POST", body));
}

function toolPath(connectorId: string, tool: string, leaf: string): string {
  return `/${encodeURIComponent(connectorId)}/tools/${encodeURIComponent(tool)}/${leaf}`;
}

/** One tool has a route of its own, which older servers have too; several are saved together. */
async function setRules(connectorId: string, rules: Record<string, ToolRule>, mine: boolean) {
  const [only, ...more] = Object.entries(rules);
  if (!only) return;
  const [tool, rule] = only;
  if (more.length === 0) {
    const path = toolPath(connectorId, tool, mine ? "my-rule" : "rule");
    await connectorsRequest(path, jsonInit("PUT", { rule }));
    return;
  }
  try {
    const path = `/${encodeURIComponent(connectorId)}/${mine ? "my-rules" : "rules"}`;
    await connectorsRequest(path, jsonInit("PUT", { rules }));
  } catch (e) {
    if (!(e instanceof ConnectorsApiError) || e.reason !== "http_404") throw e;
    throw new ConnectorsApiError(
      404,
      "update_required",
      "The server is too old to change a whole group. Change them one at a time, or update it.",
    );
  }
}

/** Sets tools' rules for everyone. */
export function setWorkspaceRules(connectorId: string, rules: Record<string, ToolRule>) {
  return setRules(connectorId, rules, false);
}

/** Makes tools stricter for the caller alone; the server refuses anything looser than the admin's. */
export function setMyRules(connectorId: string, rules: Record<string, ToolRule>) {
  return setRules(connectorId, rules, true);
}

export function refreshTools(connectorId: string): Promise<RefreshSummary> {
  return connectorsRequest(`/${encodeURIComponent(connectorId)}/refresh`, jsonInit("POST"));
}

export function setOAuthClient(connectorId: string, clientId: string, clientSecret?: string) {
  const body: Record<string, string> = { client_id: clientId.trim() };
  if (clientSecret) body.client_secret = clientSecret;
  return connectorsRequest(
    `/${encodeURIComponent(connectorId)}/oauth-client`,
    jsonInit("PUT", body),
  );
}

const STRICTNESS: Record<ToolRule, number> = { allow: 0, ask: 1, block: 2 };

export function looserThan(rule: ToolRule, limit: ToolRule): boolean {
  return STRICTNESS[rule] < STRICTNESS[limit];
}

/** Asks the provider whether it knows this app, before anything is saved. */
export function checkOAuthClient(input: {
  templateId?: string;
  connectorId?: string;
  clientId: string;
  clientSecret: string;
}): Promise<{ accepted: boolean }> {
  return connectorsRequest(
    "/oauth-client/check",
    jsonInit("POST", {
      ...(input.connectorId
        ? { connector_id: input.connectorId }
        : { template_id: input.templateId }),
      client_id: input.clientId.trim(),
      ...(input.clientSecret ? { client_secret: input.clientSecret } : {}),
    }),
  );
}

const CONNECT_REASONS: Record<string, (title: string) => string> = {
  oauth_client_required: (title) => `Your admin needs to set up ${title} first.`,
  oauth_not_configured: () =>
    "Sign-in isn't ready here yet. Ask the person who runs Neutral to finish setting it up.",
  egress_refused: (title) =>
    `Neutral isn't allowed to reach ${title}. Ask the person who runs it to allow it.`,
  oauth_discovery_unreachable: (title) => `${title} couldn't be reached. Try again in a moment.`,
  oauth_discovery_failed: (title) => `${title}'s sign-in page couldn't be opened. Try again later.`,
  oauth_registration_failed: (title) =>
    `${title} didn't accept Neutral. Try again, or ask your admin to set up ${title}.`,
  client_id_rejected: (title) => `${title} doesn't know this Client ID. Copy it again.`,
  client_secret_rejected: (title) =>
    `${title} didn't accept this client secret. Copy it again, or make a new one.`,
  client_rejected: (title) => `${title} didn't accept these. Copy the Client ID and secret again.`,
};

/** Why connecting an app failed, naming the app and nothing technical. */
export function connectErrorText(error: unknown, title: string): string {
  const words = error instanceof ConnectorsApiError ? CONNECT_REASONS[error.reason] : undefined;
  return words ? words(title) : connectorErrorText(error);
}

/** Starts the member's own OAuth sign-in; the server returns where to send the browser. */
export async function startConnectorSignIn(connectorId: string, returnTo: string) {
  const { authorize_url } = await connectorsRequest<{ authorize_url: string }>(
    `/${encodeURIComponent(connectorId)}/connect`,
    jsonInit("POST", { return_to: returnTo }),
  );
  return authorize_url;
}

/**
 * A workspace connector that signs in with OAuth: the server has no per-provider route for it
 * (operator services name theirs `mcp-<id>`), so sign-in starts at `/v1/connectors/{id}/connect`.
 */
export function isWorkspaceOAuthConnector(service: {
  id: string;
  auth: string;
  connect_provider: string;
}): boolean {
  return service.auth === "oauth" && service.connect_provider !== `mcp-${service.id}`;
}

export function asToolRule(raw: string | null): ToolRule | null {
  return raw === "allow" || raw === "ask" || raw === "block" ? raw : null;
}
