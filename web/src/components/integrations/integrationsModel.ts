import type {
  ConnectorEntry,
  ConnectorTemplate,
  ConnectorView,
  ToolRisk,
  UnreadableConnector,
} from "@/lib/connectorsApi";
import { isUnreadable } from "@/lib/connectorsApi";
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
      connector: entry,
      service,
      template,
    };
    if (entry.source === "template") {
      if (entry.template_id) addedTemplates.add(entry.template_id);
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

export function parseTab(raw: string | null): IntegrationsTab | null {
  return INTEGRATIONS_TABS.find((tab) => tab === raw) ?? null;
}
