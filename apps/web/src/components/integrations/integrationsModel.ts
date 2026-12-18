import type {
  ConnectorEntry,
  ConnectorTemplate,
  ConnectorView,
  SignIn,
  ToolRisk,
  ToolRule,
  UnreadableConnector,
} from "@/lib/connectorsApi";
import { asToolRule, isUnreadable } from "@/lib/connectorsApi";
import type { IntegrationsTabId } from "@/lib/integrationsPaths";
import type { RegistryService } from "@/lib/mcpRegistry";

export type IntegrationsTab = IntegrationsTabId;
export const INTEGRATIONS_TABS: readonly IntegrationsTab[] = ["apps", "mcp", "accounts"];
export const TAB_LABELS: Record<IntegrationsTab, string> = {
  apps: "Apps",
  mcp: "MCP servers",
  accounts: "Accounts",
};

/** What a card says about the viewer's account; nothing is shown for `not_connected`. */
export type IntegrationStatus = "connected" | "reconnect" | "not_connected" | "not_added";

export interface IntegrationItem {
  /** The URL's `item`: a connector or service id, or `template:<id>` for an app not added yet. */
  key: string;
  title: string;
  description: string;
  /** Which logo to show, by ready-made template id. */
  logoId: string | null;
  status: IntegrationStatus;
  /** An admin must set up the provider's app before anyone can connect. */
  needsSetup: boolean;
  connector?: ConnectorView;
  service?: RegistryService;
  template?: ConnectorTemplate;
}

const TEMPLATE_KEY = "template:";

export function templateKey(templateId: string): string {
  return `${TEMPLATE_KEY}${templateId}`;
}

function connectorStatus(connector: ConnectorView, service?: RegistryService): IntegrationStatus {
  if (connector.sign_in === "none") return "connected";
  const connected = service?.connected === true;
  // A refused account only matters once there is one to refuse.
  if (connected && connector.health.last_error_kind === "upstream_auth_failed") return "reconnect";
  return connected ? "connected" : "not_connected";
}

function serviceStatus(service: RegistryService): IntegrationStatus {
  return service.auth === "none" || service.connected ? "connected" : "not_connected";
}

function byTitle(a: IntegrationItem, b: IntegrationItem): number {
  return a.title.localeCompare(b.title, undefined, { sensitivity: "base" });
}

export interface IntegrationLists {
  /** Ready-made apps: the ones added here, then templates not added yet (admins only). */
  apps: IntegrationItem[];
  /** Custom connectors and the services the server manages. */
  servers: IntegrationItem[];
  unreadable: UnreadableConnector[];
}

/** Every card the page shows, from the three lists the server keeps apart. */
export function integrationLists({
  connectors,
  templates,
  services,
  includeTemplates,
}: {
  connectors: readonly ConnectorEntry[];
  templates: readonly ConnectorTemplate[];
  services: readonly RegistryService[];
  includeTemplates: boolean;
}): IntegrationLists {
  const serviceById = new Map(services.map((service) => [service.id, service]));
  const templateById = new Map(templates.map((template) => [template.id, template]));
  const apps: IntegrationItem[] = [];
  const servers: IntegrationItem[] = [];
  const unreadable: UnreadableConnector[] = [];
  const connectorIds = new Set<string>();
  const addedTemplates = new Set<string>();
  // Keep old retry copies addressable by id under MCP servers. A connected
  // instance wins over an unused one, regardless of the server's list order.
  const suggested = new Map<string, number>();
  for (const entry of connectors) {
    connectorIds.add(entry.id);
    if (isUnreadable(entry)) {
      unreadable.push(entry);
      continue;
    }
    const service = serviceById.get(entry.id);
    const template = entry.template_id ? templateById.get(entry.template_id) : undefined;
    const item: IntegrationItem = {
      key: entry.id,
      title: entry.title,
      description: template?.description ?? service?.description ?? hostOf(entry.url),
      logoId: entry.template_id,
      status: connectorStatus(entry, service),
      needsSetup: entry.needs_setup === true,
      connector: entry,
      service,
      template,
    };
    if (entry.source === "template") {
      if (entry.template_id) addedTemplates.add(entry.template_id);
      if (
        entry.template_id &&
        !entry.shared_account &&
        entry.sign_in === "oauth" &&
        (entry.id === entry.template_id ||
          (entry.id.startsWith(entry.template_id + "-") &&
            /^\d+$/.test(entry.id.slice(entry.template_id.length + 1))))
      ) {
        const group = JSON.stringify([
          entry.template_id,
          entry.template_version,
          entry.title,
          entry.url,
        ]);
        const index = suggested.get(group);
        const previous = index === undefined ? undefined : apps[index];
        if (
          previous &&
          index !== undefined &&
          (previous.status === "not_connected" || item.status === "not_connected")
        ) {
          const replace =
            previous.status === "not_connected" &&
            (item.status !== "not_connected" || entry.id === entry.template_id);
          const extra = replace ? previous : item;
          if (replace) apps[index] = item;
          servers.push({ ...extra, title: extra.title + " (" + extra.key + ")" });
          continue;
        }
        suggested.set(group, apps.length);
      }
      apps.push(item);
    } else {
      servers.push(item);
    }
  }
  for (const service of services) {
    if (connectorIds.has(service.id)) continue;
    servers.push({
      key: service.id,
      title: service.title,
      description: service.description,
      logoId: null,
      status: serviceStatus(service),
      needsSetup: false,
      service,
    });
  }
  if (includeTemplates) {
    for (const template of templates) {
      if (addedTemplates.has(template.id)) continue;
      apps.push({
        key: templateKey(template.id),
        title: template.title,
        description: template.description,
        logoId: template.id,
        status: "not_added",
        needsSetup: template.needs_setup === true,
        template,
      });
    }
  }
  return { apps: apps.sort(byTitle), servers: servers.sort(byTitle), unreadable };
}

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

/** Cards whose name or description holds every word of the query. */
export function filterItems(items: readonly IntegrationItem[], query: string): IntegrationItem[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return [...items];
  return items.filter((item) => {
    const text = `${item.title} ${item.description}`.toLowerCase();
    return words.every((word) => text.includes(word));
  });
}

/** Connected apps first; everything that still needs a Connect is suggested. */
export function splitApps(items: readonly IntegrationItem[]): {
  connected: IntegrationItem[];
  suggested: IntegrationItem[];
} {
  const connected = items.filter((i) => i.status === "connected" || i.status === "reconnect");
  const suggested = items.filter((i) => i.status === "not_connected" || i.status === "not_added");
  return { connected, suggested };
}

/** A tool's group: only a known read is read-only; unknown and destructive tools make changes. */
export function toolGroup(risk: ToolRisk | null): "read" | "change" {
  return risk === "read" ? "read" : "change";
}

/** One thing an agent can do with an app or server. */
export interface ItemTool {
  name: string;
  /** What it does, for people. */
  label: string;
  risk: ToolRisk | null;
  /** The rule in force; before an app is added, the one it would start with. */
  rule: string | null;
  /** The loosest rule this person may pick: the admin's, or anything for an admin. */
  limit: ToolRule;
  needsReview: boolean;
}

/** `getJiraIssue` or `slack_get_file` as words, without the app's own name in front. */
export function humanToolName(name: string, title: string): string {
  const words = name
    .replace(/([a-z\d])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .split(/[\s_.\-/]+/)
    .filter(Boolean);
  if (words.length > 1 && words[0]!.toLowerCase() === title.toLowerCase()) words.shift();
  const text = words
    .map((word) => (/^[A-Z\d]{2,}$/.test(word) ? word : word.toLowerCase()))
    .join(" ");
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : name;
}

export function itemTools(item: IntegrationItem, isAdmin: boolean): ItemTool[] {
  const { connector, template, service, title } = item;
  const label = (tool: { name: string; title?: string | null }) =>
    tool.title || humanToolName(tool.name, title);
  if (connector) {
    return connector.tools.map((tool) => ({
      name: tool.name,
      label: label(tool),
      risk: tool.risk,
      // An admin sets everyone's rule, so that is what the choice must show.
      rule: isAdmin ? tool.workspace_rule : tool.effective_rule,
      // A missing or unreadable rule counts as block, as it does on the server.
      limit: isAdmin ? "allow" : (asToolRule(tool.workspace_rule) ?? "block"),
      needsReview: tool.needs_review,
    }));
  }
  if (template) {
    return template.tools.map((tool) => ({
      name: tool.name,
      label: label(tool),
      risk: tool.risk,
      rule: tool.default_rule,
      limit: "allow",
      needsReview: false,
    }));
  }
  // Services the server's own file lists carry no risk or rule: the person who runs it chose them.
  return (service?.tools ?? []).map((name) => ({
    name,
    label: label({ name }),
    risk: null,
    rule: "allow",
    limit: "allow",
    needsReview: false,
  }));
}

export function signInOf(item: IntegrationItem): SignIn | "databricks" | undefined {
  return item.connector?.sign_in ?? item.template?.sign_in ?? item.service?.auth;
}

export function parseTab(raw: string | null): IntegrationsTab | null {
  return INTEGRATIONS_TABS.find((tab) => tab === raw) ?? null;
}
