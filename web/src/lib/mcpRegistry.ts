import { authenticatedFetch } from "./identity";
import { withBasePath } from "./basePath";
import { integrationsPath, POPUP_PARAM } from "./integrationsPaths";
import { databricksConnectUrl } from "./databricksIntegration";
import { isWorkspaceOAuthConnector, startConnectorSignIn } from "./connectorsApi";

export interface RegistryService {
  id: string;
  title: string;
  description: string;
  auth: "none" | "bearer" | "oauth" | "github" | "databricks";
  connected: boolean;
  tools: string[];
  connect_provider: string;
  /** The ready-made app this came from, for its logo; older servers leave it out. */
  template_id?: string | null;
}

export async function registryRequest<T>(path = "", init?: RequestInit): Promise<T> {
  const response = await authenticatedFetch(`/v1/mcp-registry/services${path}`, init);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === "string" ? body.detail : "MCP registry request failed");
  }
  return response.json() as Promise<T>;
}

export function authorizeRegistryService(
  service: RegistryService,
  signal: AbortSignal,
  workspace?: string,
) {
  if (service.auth === "databricks" && !workspace?.trim()) {
    return Promise.reject(new Error("Enter your Databricks workspace URL."));
  }
  // The Apps tab leaves the outcome in the URL for this window to read.
  const returnTo = withBasePath(`${integrationsPath("apps")}&${POPUP_PARAM}=1`);
  const [returnPath] = returnTo.split("?");
  const workspaceConnector = isWorkspaceOAuthConnector(service);
  const url = workspaceConnector
    ? null
    : service.auth === "databricks"
      ? databricksConnectUrl(workspace!.trim(), returnTo)
      : withBasePath(
          `/v1/connections/${encodeURIComponent(service.connect_provider)}/connect?return_to=${encodeURIComponent(returnTo)}`,
        );
  // Opened before any await, so the browser still counts it as the user's click.
  const popup = window.open("about:blank", "_blank", "popup,width=600,height=720");
  if (!popup) return Promise.reject(new Error("Allow pop-ups to connect this account."));
  // The provider page must not be able to navigate the session window.
  popup.opener = null;
  if (url) popup.location.href = url;
  // A workspace connector's callback marks the page with `connector_oauth`, not the provider id.
  const marker = workspaceConnector ? "connector_oauth" : service.connect_provider;
  return new Promise<void>((resolve, reject) => {
    let done = false;
    const finish = (error?: string) => {
      if (done) return;
      done = true;
      window.clearInterval(interval);
      window.clearTimeout(timeout);
      signal.removeEventListener("abort", cancel);
      popup.close();
      if (error) reject(new Error(error));
      else resolve();
    };
    const cancel = () => finish("Sign-in cancelled. Try again when ready.");
    const interval = window.setInterval(() => {
      if (popup.closed) {
        cancel();
        return;
      }
      try {
        const location = new URL(popup.location.href);
        if (location.origin !== window.location.origin || location.pathname !== returnPath) return;
        const status = location.searchParams.get(marker);
        const otherConnector =
          workspaceConnector && location.searchParams.get("connector") !== service.id;
        if (status === "connected" && otherConnector) return;
        if (status === "connected") finish();
        else if (status === "error") finish("Sign-in failed. Please try again.");
      } catch {
        // The provider's cross-origin page is unreadable until it redirects back.
      }
    }, 500);
    const timeout = window.setTimeout(
      () => finish("Sign-in timed out. Please try again."),
      300_000,
    );
    signal.addEventListener("abort", cancel, { once: true });
    if (signal.aborted) cancel();
    if (workspaceConnector) {
      startConnectorSignIn(service.id, returnTo).then(
        (authorizeUrl) => {
          if (!popup.closed) popup.location.href = authorizeUrl;
        },
        (e: unknown) => finish(e instanceof Error ? e.message : "Sign-in could not start."),
      );
    }
  });
}

function accountPath(serviceId: string): string {
  return `/${encodeURIComponent(serviceId)}/connection`;
}

/** Saves the caller's own key or token for a service; it is never read back. */
export async function saveAccountKey(serviceId: string, token: string): Promise<void> {
  await registryRequest(accountPath(serviceId), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
}

/** Forgets the caller's own account for a service. */
export async function disconnectAccount(serviceId: string): Promise<void> {
  await registryRequest(accountPath(serviceId), { method: "DELETE" });
}

/** Lists a connected service's tools with the caller's account, to show the account works. */
export function testAccount(serviceId: string): Promise<{ tools: string[] }> {
  return registryRequest(`/${encodeURIComponent(serviceId)}/test`, { method: "POST" });
}

/** Where the browser goes to sign a service's account in, coming back to `returnTo`. */
export async function accountSignInUrl(service: RegistryService, returnTo: string) {
  if (isWorkspaceOAuthConnector(service)) return startConnectorSignIn(service.id, returnTo);
  return providerSignInUrl(service.connect_provider, returnTo);
}

export function providerSignInUrl(provider: string, returnTo: string): string {
  return withBasePath(
    `/v1/connections/${encodeURIComponent(provider)}/connect?return_to=${encodeURIComponent(returnTo)}`,
  );
}
