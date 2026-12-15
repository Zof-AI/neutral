import { settingsEntry } from "./types";

// The page's tabs: a search result on a hidden tab reveals the tab that shows it.
export const INTEGRATIONS_TABS_ENTRY = settingsEntry({
  id: "integrations-tabs",
  section: "integrations",
  label: "Integrations",
  description:
    "Apps and MCP servers your agents can use, and the accounts your sandboxes sign in with.",
  keywords: ["integrations", "apps", "mcp", "connectors", "accounts"],
  parts: { tab: "Integrations view" },
  partChoices: { tab: ["Apps", "MCP servers", "Accounts"] },
  presence: { tab: { states: ["several tabs"] } },
});

const APPS_TAB = { entry: "integrations-tabs", part: "tab", choice: "Apps" } as const;
const MCP_TAB = { entry: "integrations-tabs", part: "tab", choice: "MCP servers" } as const;
const ACCOUNTS_TAB = { entry: "integrations-tabs", part: "tab", choice: "Accounts" } as const;

const CARD_ACTIONS = {
  open: { dataName: true },
  connect: "Connect",
  reconnect: "Reconnect",
} as const;

export const CONNECTORS_ENTRY = settingsEntry({
  id: "connectors",
  available: (availability) => availability.mcpServices,
  section: "integrations",
  page: "Apps",
  label: "Apps",
  description:
    "Ready-made apps for this workspace. Connect your account, then choose which tools run, ask first, or stay blocked.",
  keywords: ["apps", "connectors", "connect", "oauth", "sign in", "slack", "github", "notion"],
  parts: { search: "Search apps", retry: "Retry loading apps" },
  presence: { retry: { states: ["load failed"] } },
  // Each card opens by the app's name; its Connect or Reconnect acts on that card's app.
  regions: {
    connected: { rowActions: CARD_ACTIONS },
    suggested: { rowActions: CARD_ACTIONS },
  },
  revealedBy: APPS_TAB,
});

export const MCP_SERVERS_ENTRY = settingsEntry({
  id: "mcp-servers",
  available: (availability) => availability.mcpServices,
  section: "integrations",
  page: "MCP servers",
  label: "MCP servers",
  description:
    "Your own MCP servers and the services this server manages. Add a server by its URL, test it, then set its tool rules.",
  keywords: ["mcp", "servers", "custom", "url", "add", "test", "services", "managed"],
  parts: {
    search: "Search MCP servers",
    add: "Add MCP server",
    retry: "Retry loading MCP servers",
    title: "Name",
    url: "Server URL",
    key: "Token (optional)",
    test: "Test",
    save: "Add",
    next: "Connect",
  },
  presence: {
    add: { states: ["admin"] },
    retry: { states: ["load failed"] },
    title: { overlay: "add", states: ["server form"] },
    url: { overlay: "add", states: ["server form"] },
    key: { overlay: "add", states: ["server form"] },
    test: { overlay: "add", states: ["server form"] },
    save: { overlay: "add", states: ["server form"] },
    next: { overlay: "add", states: ["added"] },
  },
  nameAlternatives: { test: { busy: "Testing…" }, save: { busy: "Adding…" } },
  // Kept by its opener: the add button shows only to admins.
  overlays: { add: { dialogActions: ["Close", "Cancel", "Done"], captured: true } },
  regions: { active: { rowActions: { open: { dataName: true } } } },
  revealedBy: MCP_TAB,
});

// One app's or server's details. Each action shows only when it applies to that item.
export const INTEGRATION_DETAIL_ENTRY = settingsEntry({
  id: "integration-detail",
  available: (availability) => availability.mcpServices,
  section: "integrations",
  label: "Details",
  description:
    "An app's or server's sign-in and its tools. Admins set each tool to allow, ask or block; members can make a tool stricter for themselves.",
  keywords: ["tools", "allow", "ask", "block", "rules", "disconnect", "refresh", "key", "token"],
  parts: {
    close: "Close details",
    connect: "Connect",
    reconnect: "Reconnect",
    addKey: "Add my key",
    replaceKey: "Replace my key",
    key: "Key",
    saveKey: "Save key",
    test: "Test connection",
    disconnect: "Disconnect",
    manageAccount: "Manage in Accounts",
    refreshTools: "Refresh tools",
    setOAuthApp: "Set OAuth app",
    clientId: "Client ID",
    clientSecret: "Client secret",
    saveOAuthApp: "Save OAuth app",
  },
  nameTemplates: {
    key: { before: "Key for " },
    clientId: { before: "Client ID for " },
    clientSecret: { before: "Client secret for " },
  },
  presence: {
    connect: { states: ["can connect"] },
    reconnect: { states: ["signed in"] },
    addKey: { states: ["needs a key"] },
    replaceKey: { states: ["key saved"] },
    key: { states: ["key form"] },
    saveKey: { states: ["key form"] },
    test: { states: ["can test"] },
    disconnect: { states: ["own account connected"] },
    manageAccount: { states: ["provider account"] },
    refreshTools: { states: ["admin connector"] },
    setOAuthApp: { states: ["admin OAuth connector"] },
    clientId: { states: ["OAuth app form"] },
    clientSecret: { states: ["OAuth app form"] },
    saveOAuthApp: { states: ["OAuth app form"] },
  },
  // Each tool's rule: the workspace's for admins, the member's own for everyone else.
  regions: {
    tools: {
      rowFields: {
        workspaceRule: { before: "Workspace rule for " },
        myRule: { before: "My rule for " },
      },
    },
  },
  revealedBy: "connectors",
});

// Shown on the Apps and MCP servers tabs when the server has no credential key, so the page says why.
export const CONNECTORS_OFF_ENTRY = settingsEntry({
  id: "connectors-off",
  available: (availability) => !availability.mcpServices,
  section: "integrations",
  label: "How to turn on connectors",
  description:
    "Connectors are off on this server. They need a key that encrypts each sign-in; a server on this machine makes one for you.",
  keywords: ["connectors", "mcp", "apps", "off", "turn on", "key", "credential", "local"],
});

export const GITHUB_CONNECTION_ENTRY = settingsEntry({
  id: "github-connection",
  page: "Accounts",
  revealedBy: ACCOUNTS_TAB,
  available: (availability) => availability.integrationProviders.github,
  section: "integrations",
  label: "GitHub",
  description:
    "Connect GitHub to use your gh and git credentials and add your public SSH keys in new sandboxes.",
  keywords: ["github", "gh", "ssh keys", "credentials", "sandbox", "connect"],
  parts: {
    connect: "Connect GitHub",
    disconnect: "Disconnect",
    manageInstallation: "Manage installation",
  },
  // While the status is checking or couldn't be read, the row shows that instead of parts.
  presence: {
    connect: { states: ["not connected"] },
    disconnect: { states: ["connected"] },
    manageInstallation: { states: ["install link"] },
  },
});

export const DATABRICKS_CONNECTION_ENTRY = settingsEntry({
  id: "databricks-connection",
  page: "Accounts",
  revealedBy: ACCOUNTS_TAB,
  available: (availability) => availability.integrationProviders.databricks,
  section: "integrations",
  label: "Databricks",
  description:
    "Connect a Databricks workspace to access Unity Gateway (MCP and model serving) as you in new sandboxes.",
  keywords: ["databricks", "workspace", "unity gateway", "mcp", "model serving", "connect"],
  parts: {
    workspace: "Databricks workspace host",
    connect: "Connect Databricks",
    disconnect: "Disconnect",
  },
  presence: {
    workspace: { states: ["not connected"] },
    connect: { states: ["not connected"] },
    disconnect: { states: ["connected"] },
  },
});

export const ZOF_CONNECTION_ENTRY = settingsEntry({
  id: "zof-workspace-connection",
  page: "Accounts",
  revealedBy: ACCOUNTS_TAB,
  available: (availability) => availability.integrationProviders.zof,
  section: "integrations",
  label: "Zof workspace",
  description:
    "Connect your Zof account to ask about workspace data you can read. Your workspace answers are private. Only you can open them in chat.",
  keywords: ["zof", "workspace", "company", "account", "connect"],
  parts: {
    connect: "Connect Zof workspace",
    approve: "Open Zof Console",
    disconnect: "Disconnect Zof workspace",
    retry: "Retry connection status",
  },
  presence: {
    connect: { states: ["not connected"] },
    approve: { states: ["awaiting setup", "awaiting approval"] },
    disconnect: { states: ["connected", "connection changed"] },
    retry: { states: ["unavailable", "connection changed"] },
  },
});

export const INTEGRATION_SETTINGS = [
  INTEGRATIONS_TABS_ENTRY,
  CONNECTORS_ENTRY,
  MCP_SERVERS_ENTRY,
  INTEGRATION_DETAIL_ENTRY,
  CONNECTORS_OFF_ENTRY,
  GITHUB_CONNECTION_ENTRY,
  DATABRICKS_CONNECTION_ENTRY,
  ZOF_CONNECTION_ENTRY,
] as const;
