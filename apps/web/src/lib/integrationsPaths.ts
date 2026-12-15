export type IntegrationsTabId = "apps" | "mcp" | "accounts";

/** A link into Settings → Integrations: the tab, and the item whose details open there. */
export function integrationsPath(tab: IntegrationsTabId, item?: string): string {
  const params = new URLSearchParams({ tab });
  if (item) params.set("item", item);
  return `/settings/integrations?${params.toString()}`;
}

/** Where a managed service is signed in by hand: Databricks on Accounts, others in their details. */
export function serviceSettingsPath(service: { id: string; auth: string }): string {
  return service.auth === "databricks"
    ? integrationsPath("accounts")
    : integrationsPath("mcp", service.id);
}

/** Marks a sign-in running in a pop-up: its opener reads the outcome from this page's URL. */
export const POPUP_PARAM = "popup";
