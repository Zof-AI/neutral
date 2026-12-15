import { settingsEntry } from "./types";

export const MCP_SERVICES_ENTRY = settingsEntry({
  id: "mcp-services",
  available: (availability) => availability.mcpServices,
  section: "mcp",
  label: "Managed MCP services",
  description:
    "Connect once, then add these tools to any session. Your accounts are reused across sessions on local machines, remote hosts, and sandboxes in this workspace.",
  keywords: ["mcp", "tools", "services", "connect", "token", "oauth", "accounts"],
  parts: { manageConnectors: "Manage connectors" },
  presence: { manageConnectors: { states: ["admin"] } },
  // The server's services: each card's own actions, by name; none of their data is searchable.
  regions: {
    services: {
      rowActions: {
        connect: "Connect",
        updateToken: "Update token",
        reconnect: "Reconnect",
        test: "Test connection",
        disconnect: "Disconnect",
        saveToken: "Save token",
        manageAccount: "Manage account in Sandbox Integrations",
      },
      rowFields: { token: { before: "Token for " } },
    },
  },
});

export const CONNECTORS_ENTRY = settingsEntry({
  id: "connectors",
  available: (availability) => availability.mcpServices,
  section: "mcp",
  label: "Connectors",
  description:
    "Workspace connectors and their tools. Admins add connectors and set each tool to allow, ask or block; members connect their accounts and can make a tool stricter for themselves.",
  keywords: ["connectors", "mcp", "tools", "allow", "ask", "block", "rules", "oauth", "refresh"],
  parts: {
    add: "Add connector",
    retry: "Retry loading connectors",
    title: "Name",
    url: "Server URL",
    key: "Token (optional)",
    byUrl: "Add MCP server",
    test: "Test",
    save: "Add",
    next: "Connect",
  },
  // Admins add connectors; the MCP server form replaces the add dialog's list on screen.
  presence: {
    add: { states: ["admin"] },
    retry: { states: ["load failed"] },
    title: { overlay: "add", states: ["server form"] },
    url: { overlay: "add", states: ["server form"] },
    key: { overlay: "add", states: ["server form"] },
    byUrl: { overlay: "add", states: ["choosing"] },
    test: { overlay: "add", states: ["server form"] },
    save: { overlay: "add", states: ["server form"] },
    next: { overlay: "add", states: ["added"] },
  },
  nameAlternatives: { test: { busy: "Testing…" }, save: { busy: "Adding…" } },
  // Kept by its opener: the add button shows only to admins.
  overlays: { add: { dialogActions: ["Close", "Cancel", "Done"], captured: true } },
  // Each connector card's own actions, by name; connector data is never searchable.
  regions: {
    // The add dialog's ready-made entries, each added by a button named for it.
    templates: { rowActions: { add: { dataName: true } } },
    // A connector's tools, each with the workspace rule (admins) or the member's own rule.
    tools: {
      rowFields: {
        workspaceRule: { before: "Workspace rule for " },
        myRule: { before: "My rule for " },
      },
    },
    connectors: {
      rowActions: {
        refreshTools: "Refresh tools",
        connect: "Connect",
        reconnect: "Reconnect",
        addKey: "Add my key",
        replaceKey: "Replace my key",
        saveKey: "Save key",
        setOAuthApp: "Set OAuth app",
        saveOAuthApp: "Save OAuth app",
        manageAccount: "Uses your GitHub connection. Manage it in Sandbox Integrations",
      },
      rowFields: {
        key: { before: "Key for " },
        clientId: { before: "Client ID for " },
        clientSecret: { before: "Client secret for " },
      },
    },
  },
});

// Shown instead of the two above when the server has no credential key, so the page says why.
export const CONNECTORS_OFF_ENTRY = settingsEntry({
  id: "connectors-off",
  available: (availability) => !availability.mcpServices,
  section: "mcp",
  label: "How to turn on connectors",
  description:
    "Connectors are off on this server. They need a key that encrypts each sign-in; a server on this machine makes one for you.",
  keywords: ["connectors", "mcp", "off", "turn on", "key", "credential", "local"],
});

export const MCP_SETTINGS = [MCP_SERVICES_ENTRY, CONNECTORS_ENTRY, CONNECTORS_OFF_ENTRY] as const;
