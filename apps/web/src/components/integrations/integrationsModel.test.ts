import { describe, expect, it } from "vitest";
import { notesTemplate, tracker } from "@/test/connectorsTestServer";
import type { RegistryService } from "@/lib/mcpRegistry";
import {
  filterItems,
  humanToolName,
  integrationLists,
  splitApps,
  templateKey,
  toolGroup,
} from "./integrationsModel";

const service = (id: string, connected: boolean, auth: RegistryService["auth"] = "oauth") => ({
  id,
  title: id,
  description: `${id} service`,
  auth,
  connected,
  tools: [],
  connect_provider: auth,
});

const fromTemplate = {
  ...tracker,
  id: "notes",
  title: "Notes",
  source: "template" as const,
  template_id: "notes",
};

describe("integrationLists", () => {
  it("puts ready-made apps on Apps and custom servers and managed services on MCP servers", () => {
    const lists = integrationLists({
      connectors: [fromTemplate, tracker],
      templates: [notesTemplate, { ...notesTemplate, id: "wiki", title: "Wiki" }],
      services: [
        service("notes", true),
        service("tracker", false),
        service("weather", true, "none"),
      ],
      includeTemplates: true,
    });
    expect(lists.apps.map((i) => [i.key, i.status])).toEqual([
      ["notes", "connected"],
      [templateKey("wiki"), "not_added"],
    ]);
    expect(lists.servers.map((i) => [i.key, i.status])).toEqual([
      ["weather", "connected"],
      ["tracker", "not_connected"],
    ]);
  });

  it("keeps a retry copy manageable and favors the signed-in app", () => {
    const retry = { ...fromTemplate, id: "notes-2" };
    const lists = (services: RegistryService[]) =>
      integrationLists({
        connectors: [retry, fromTemplate],
        templates: [notesTemplate],
        services,
        includeTemplates: true,
      });
    expect(lists([]).apps.map((i) => i.key)).toEqual(["notes"]);
    expect(lists([]).servers.map((i) => i.title)).toEqual(["Notes (notes-2)"]);
    expect(lists([service("notes-2", true)]).apps.map((i) => i.key)).toEqual(["notes-2"]);
    expect(lists([service("notes-2", true), service("notes", true)]).apps).toHaveLength(2);
  });

  it("offers templates only when asked, so members never see apps they can't add", () => {
    const lists = integrationLists({
      connectors: [],
      templates: [notesTemplate],
      services: [],
      includeTemplates: false,
    });
    expect(lists.apps).toEqual([]);
  });

  it("asks for a reconnect only when a connected account was refused", () => {
    const refused = {
      ...fromTemplate,
      health: { ...fromTemplate.health, last_error_kind: "upstream_auth_failed" },
    };
    const connected = integrationLists({
      connectors: [refused],
      templates: [],
      services: [service("notes", true)],
      includeTemplates: false,
    });
    const notConnected = integrationLists({
      connectors: [refused],
      templates: [],
      services: [service("notes", false)],
      includeTemplates: false,
    });
    expect(connected.apps[0]?.status).toBe("reconnect");
    expect(notConnected.apps[0]?.status).toBe("not_connected");
  });

  it("keeps unreadable connectors apart", () => {
    const unreadable = {
      id: "old",
      unreadable: true as const,
      reason: "x",
      message: "Can't read.",
    };
    const lists = integrationLists({
      connectors: [unreadable],
      templates: [],
      services: [],
      includeTemplates: true,
    });
    expect(lists.unreadable).toEqual([unreadable]);
    expect(lists.servers).toEqual([]);
  });
});

describe("filterItems and splitApps", () => {
  const lists = integrationLists({
    connectors: [fromTemplate],
    templates: [
      notesTemplate,
      { ...notesTemplate, id: "chat", title: "Chat", description: "Messages" },
    ],
    services: [service("notes", true)],
    includeTemplates: true,
  });

  it("matches every word against the name and description", () => {
    expect(filterItems(lists.apps, "MESSAGES").map((i) => i.title)).toEqual(["Chat"]);
    expect(filterItems(lists.apps, "team notes").map((i) => i.title)).toEqual(["Notes"]);
    expect(filterItems(lists.apps, "  ")).toHaveLength(2);
  });

  it("suggests what still needs a Connect", () => {
    const { connected, suggested } = splitApps(lists.apps);
    expect(connected.map((i) => i.title)).toEqual(["Notes"]);
    expect(suggested.map((i) => i.title)).toEqual(["Chat"]);
  });
});

it("counts unknown and destructive tools as making changes", () => {
  expect(toolGroup("read")).toBe("read");
  expect(toolGroup("write")).toBe("change");
  expect(toolGroup("destructive")).toBe("change");
  expect(toolGroup(null)).toBe("change");
});

it("turns a tool's name into words a person would read", () => {
  expect(humanToolName("get_file_contents", "GitHub")).toBe("Get file contents");
  expect(humanToolName("getJiraIssue", "Atlassian")).toBe("Get jira issue");
  expect(humanToolName("notion-create-pages", "Notion")).toBe("Create pages");
  expect(humanToolName("searchUsingJQL", "Tracker")).toBe("Search using JQL");
  expect(humanToolName("___", "Tracker")).toBe("___");
});
