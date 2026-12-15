import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import type { ConnectorTemplate, ConnectorView } from "@/lib/connectorsApi";
import { fakeServer, json, notesTemplate, tracker } from "@/test/connectorsTestServer";
import { IntegrationsSettings, type IntegrationsSettingsProps } from "./IntegrationsSettings";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const server = vi.hoisted(() => ({ login_url: "/login" as string | null }));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => server }));

const chatTemplate: ConnectorTemplate = {
  ...notesTemplate,
  id: "slack",
  title: "Team chat",
  description: "Search and read messages in team channels.",
  tools: [
    { name: "search_messages", risk: "read", default_rule: "ask" },
    { name: "post_message", risk: "write", default_rule: "block" },
  ],
};

/** A ready-made app added from `template`. */
function app(id: string, title: string, template: string, extra: Partial<ConnectorView> = {}) {
  return {
    ...tracker,
    id,
    title,
    source: "template" as const,
    template_id: template,
    template_version: 1,
    url_query_set: undefined,
    health: { ...tracker.health, status: "ok" as const, last_error_kind: null },
    ...extra,
  };
}

const registryOf = (services: { id: string; auth: string; connected: boolean }[]) =>
  json({
    data: services.map((s) => ({
      title: s.id,
      description: `${s.id} service`,
      tools: [],
      connect_provider: s.auth,
      ...s,
    })),
    next_cursor: null,
  });

function serve(routes: Parameters<typeof fakeServer>[0]) {
  const server = fakeServer({
    "GET /v1/mcp-registry/services": registryOf([]),
    "GET /v1/connectors": json({ data: [] }),
    "GET /v1/connectors/templates": json({ data: [notesTemplate, chatTemplate] }),
    ...routes,
  });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  return server;
}

function Where() {
  const { pathname, search } = useLocation();
  return <span data-testid="where">{`${pathname}${search}`}</span>;
}

function renderPage(path: string, props: Partial<IntegrationsSettingsProps> = {}) {
  window.history.replaceState(null, "", path.split("?")[0]);
  return render(
    <MemoryRouter initialEntries={[path]}>
      <IntegrationsSettings
        mcpOn
        isAdmin
        providers={[]}
        accounts={<p>Accounts panel</p>}
        {...props}
      />
      <Where />
    </MemoryRouter>,
  );
}

const where = () => screen.getByTestId("where").textContent;

beforeEach(() => {
  vi.mocked(authenticatedFetch).mockReset();
});
afterEach(() => {
  vi.restoreAllMocks();
});

describe("Settings > Integrations tabs", () => {
  it("mentions sandbox accounts only when there is an Accounts tab", () => {
    serve({});
    const { unmount } = renderPage("/settings/integrations");
    expect(screen.getByText("Apps and MCP servers your agents can use.")).toBeInTheDocument();
    unmount();
    renderPage("/settings/integrations", { providers: ["github"] });
    expect(screen.getByText(/the accounts your sandboxes sign in with/)).toBeInTheDocument();
  });

  it("opens the tab the URL names, and keeps a switch in the URL", async () => {
    serve({});
    renderPage("/settings/integrations?tab=mcp", { providers: ["github"] });
    expect(screen.getByRole("tab", { name: "MCP servers" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await userEvent.click(screen.getByRole("tab", { name: "Accounts" }));
    expect(where()).toBe("/settings/integrations?tab=accounts");
    expect(screen.getByText("Accounts panel")).toBeVisible();
    await userEvent.click(screen.getByRole("tab", { name: "Apps" }));
    expect(where()).toBe("/settings/integrations?tab=apps");
    expect(await screen.findByRole("button", { name: "Team chat" })).toBeVisible();
  });

  it("opens the tab of the row a search result names", async () => {
    serve({});
    renderPage("/settings/integrations#mcp-servers", { providers: ["github"] });
    expect(screen.getByRole("tab", { name: "MCP servers" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("lands sandbox account callbacks on Accounts", () => {
    serve({});
    renderPage("/settings/integrations?github=connected", { providers: ["github"] });
    expect(screen.getByRole("tab", { name: "Accounts" })).toHaveAttribute("aria-selected", "true");
  });

  it("shows admins the off notice when connectors are off, and members only Accounts", () => {
    serve({});
    const { unmount } = renderPage("/settings/integrations", {
      mcpOn: false,
      providers: ["github"],
    });
    expect(screen.getByRole("tab", { name: "Accounts" })).toHaveAttribute("aria-selected", "true");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Apps" }));
    expect(screen.getByText("Connectors are off on this server.")).toBeVisible();
    expect(screen.getByRole("link", { name: "How to turn on connectors" })).toHaveAttribute(
      "href",
      "https://github.com/Zof-AI/zof-neutral#connectors-on-your-machine",
    );
    unmount();
    renderPage("/settings/integrations", { mcpOn: false, isAdmin: false, providers: ["github"] });
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.getByText("Accounts panel")).toBeVisible();
    expect(screen.queryByText("Connectors are off on this server.")).toBeNull();
  });

  it("tells a member who opens the page directly to ask an admin, without server settings", () => {
    serve({});
    renderPage("/settings/integrations", { mcpOn: false, isAdmin: false });
    expect(
      screen.getByText("Connectors are off on this server. Ask your admin to turn them on."),
    ).toBeVisible();
    expect(document.body.textContent).not.toContain("ZOF_NEUTRAL_");
    expect(screen.queryByRole("link", { name: "How to turn on connectors" })).toBeNull();
  });

  it("never fetches connectors while they are off", () => {
    const server = serve({});
    renderPage("/settings/integrations", { mcpOn: false });
    expect(server.calls).toEqual([]);
  });
});

describe("Settings > Integrations > Apps", () => {
  it("sorts apps into Connected and Suggested, with status only where it matters", async () => {
    serve({
      "GET /v1/connectors": json({
        data: [
          app("notes", "Notes", "notes"),
          app("chat", "Team chat", "slack", {
            health: { ...tracker.health, last_error_kind: "upstream_auth_failed" },
          }),
        ],
      }),
      "GET /v1/mcp-registry/services": registryOf([
        { id: "notes", auth: "oauth", connected: true },
        { id: "chat", auth: "oauth", connected: true },
      ]),
      "GET /v1/connectors/templates": json({
        data: [
          notesTemplate,
          chatTemplate,
          { ...notesTemplate, id: "wiki", title: "Wiki", description: "Team wiki." },
        ],
      }),
    });
    renderPage("/settings/integrations");
    const connected = await screen.findByRole("heading", { name: "Connected" });
    const connectedList = connected.parentElement!;
    expect(within(connectedList).getByRole("button", { name: "Notes" })).toBeVisible();
    const notesCard = within(connectedList).getByRole("button", { name: "Notes" }).closest("li")!;
    expect(within(notesCard).getByText("Connected")).toBeVisible();
    expect(within(connectedList).getByText("Reconnect needed")).toBeVisible();
    expect(within(connectedList).getByRole("button", { name: "Reconnect" })).toBeVisible();
    const suggested = screen.getByRole("heading", { name: "Suggested" }).parentElement!;
    expect(within(suggested).getByRole("button", { name: "Wiki" })).toBeVisible();
    expect(within(suggested).getByRole("button", { name: "Connect" })).toBeVisible();
    // Internal verification wording never reaches the page.
    expect(document.body.textContent).not.toMatch(/probe|verified/i);
  });

  it("filters the grid by name or description", async () => {
    serve({});
    renderPage("/settings/integrations");
    await screen.findByRole("button", { name: "Team chat" });
    await userEvent.type(screen.getByRole("searchbox", { name: "Search apps" }), "messages");
    expect(screen.getByRole("button", { name: "Team chat" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Notes" })).toBeNull();
    await userEvent.clear(screen.getByRole("searchbox", { name: "Search apps" }));
    await userEvent.type(screen.getByRole("searchbox", { name: "Search apps" }), "nothing like it");
    expect(screen.getByText("No apps match your search.")).toBeVisible();
  });

  it("shows members no apps they can't add", async () => {
    serve({});
    renderPage("/settings/integrations", { isAdmin: false });
    expect(await screen.findByText("No apps yet. Ask a workspace admin to add one.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Team chat" })).toBeNull();
  });

  it("adds a suggested app on its first Connect, then starts its sign-in", async () => {
    let added = false;
    const server = serve({
      "GET /v1/connectors": () =>
        json({ data: added ? [app("slack", "Team chat", "slack", { tools: [] })] : [] }),
      "POST /v1/connectors": () => {
        added = true;
        return json(app("slack", "Team chat", "slack", { tools: [] }), 201);
      },
      "POST /v1/connectors/slack/connect": json({
        authorize_url: "https://auth.example.com/authorize?state=x",
      }),
    });
    const navigate = vi.fn();
    renderPage("/settings/integrations", { navigate });
    const card = (await screen.findByRole("button", { name: "Team chat" })).closest("li")!;
    await userEvent.click(within(card).getByRole("button", { name: "Connect" }));
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("https://auth.example.com/authorize?state=x"),
    );
    const keys = server.calls.map((call) => call.key);
    expect(keys.indexOf("POST /v1/connectors")).toBeLessThan(
      keys.indexOf("POST /v1/connectors/slack/connect"),
    );
    expect(server.calls).toContainEqual({
      key: "POST /v1/connectors",
      body: { template_id: "slack" },
    });
    expect(server.calls).toContainEqual({
      key: "POST /v1/connectors/slack/connect",
      body: { return_to: "/settings/integrations?tab=apps&item=slack" },
    });
  });

  it("keeps a new app's details open and says why its sign-in could not start", async () => {
    let added = false;
    serve({
      "GET /v1/connectors": () => json({ data: added ? [app("slack", "Team chat", "slack")] : [] }),
      "POST /v1/connectors": () => {
        added = true;
        return json(app("slack", "Team chat", "slack"), 201);
      },
      "POST /v1/connectors/slack/connect": json(
        { reason: "oauth_client_required", message: "An admin must set an OAuth app first." },
        409,
      ),
    });
    renderPage("/settings/integrations?tab=apps&item=template%3Aslack");
    const details = await screen.findByRole("complementary", { name: "Details" });
    await userEvent.click(within(details).getByRole("button", { name: "Connect" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("An admin must set an OAuth app first.");
    await waitFor(() => expect(where()).toBe("/settings/integrations?tab=apps&item=slack"));
    expect(await screen.findByRole("button", { name: "Set OAuth app" })).toBeVisible();
    // An open item hides the list on narrow screens, so the reason must sit outside both.
    expect(alert.closest("[class*='@container/integrations']")).toBeNull();
  });

  it("says why a Connect failed", async () => {
    serve({
      "POST /v1/connectors": json(
        { reason: "egress_refused", message: "That address is outside the allowed network." },
        400,
      ),
    });
    renderPage("/settings/integrations");
    const card = (await screen.findByRole("button", { name: "Notes" })).closest("li")!;
    await userEvent.click(within(card).getByRole("button", { name: "Connect" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Notes: That address is outside the allowed network.",
    );
  });

  it("opens a card's details, groups its tools, and saves a rule", async () => {
    let saved = false;
    const server = serve({
      "GET /v1/connectors": () =>
        json({
          data: [
            app("tracker", "Work tracker", "notes", {
              tools: saved
                ? [tracker.tools[0]!, { ...tracker.tools[1]!, workspace_rule: "block" }]
                : tracker.tools,
            }),
          ],
        }),
      "PUT /v1/connectors/tracker/tools/close_ticket/rule": () => {
        saved = true;
        return json({ rule: "block" });
      },
    });
    renderPage("/settings/integrations");
    await userEvent.click(await screen.findByRole("button", { name: "Work tracker" }));
    expect(where()).toBe("/settings/integrations?tab=apps&item=tracker");
    const heading = await screen.findByRole("heading", { name: "Work tracker" });
    await waitFor(() => expect(heading).toHaveFocus());
    const readOnly = screen.getByRole("region", { name: "Read-only" });
    expect(within(readOnly).getByText("read_ticket")).toBeVisible();
    const changes = screen.getByRole("region", { name: "Makes changes" });
    const select = within(changes).getByLabelText("Workspace rule for close_ticket");
    fireEvent.change(select, { target: { value: "block" } });
    expect(await screen.findByText("Saved")).toBeVisible();
    expect(server.calls).toContainEqual({
      key: "PUT /v1/connectors/tracker/tools/close_ticket/rule",
      body: { rule: "block" },
    });
    await waitFor(() =>
      expect(screen.getByLabelText("Workspace rule for close_ticket")).toHaveValue("block"),
    );
  });

  it("closes the details on Escape and gives focus back to the card", async () => {
    serve({ "GET /v1/connectors": json({ data: [app("tracker", "Work tracker", "notes")] }) });
    renderPage("/settings/integrations");
    const card = await screen.findByRole("button", { name: "Work tracker" });
    await userEvent.click(card);
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Work tracker" })).toHaveFocus(),
    );
    await userEvent.keyboard("{Escape}");
    expect(where()).toBe("/settings/integrations?tab=apps");
    await waitFor(() => expect(screen.getByRole("button", { name: "Work tracker" })).toHaveFocus());
  });

  it("lets a member only make a tool stricter", async () => {
    serve({
      "GET /v1/connectors": json({ data: [app("tracker", "Work tracker", "notes")] }),
    });
    renderPage("/settings/integrations?tab=apps&item=tracker", { isAdmin: false });
    const select = await screen.findByLabelText("My rule for close_ticket");
    const option = (name: string) =>
      within(select).getByRole("option", { name }) as HTMLOptionElement;
    expect(option("Allow").disabled).toBe(true);
    expect(option("Block").disabled).toBe(false);
    expect(screen.queryByLabelText("Workspace rule for close_ticket")).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh tools" })).toBeNull();
  });

  it("explains a failed sign-in callback once, then clears its markers from the URL", async () => {
    serve({});
    renderPage(
      "/settings/integrations?tab=apps&item=x&connector=x&connector_oauth=error&reason=sign_in_expired&mcp-y=error",
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("Sign-in expired. Connect again.");
    await waitFor(() => expect(where()).toBe("/settings/integrations?tab=apps&item=x"));
    expect(screen.getByRole("alert")).toHaveTextContent("Sign-in expired. Connect again.");
  });

  it("labels the key and OAuth app fields", async () => {
    serve({
      "GET /v1/connectors": json({
        data: [
          app("tracker", "Work tracker", "notes"),
          { ...tracker, id: "logs", title: "Logs", sign_in: "bearer" },
        ],
      }),
    });
    renderPage("/settings/integrations?tab=apps&item=tracker");
    await userEvent.click(await screen.findByRole("button", { name: "Set OAuth app" }));
    expect(screen.getByText("Client ID", { selector: "label" })).toBeVisible();
    expect(screen.getByText("Client secret", { selector: "label" })).toBeVisible();
    expect(screen.getByLabelText("Client ID for Work tracker")).toBeVisible();
  });

  it("offers Retry when apps fail to load, and recovers", async () => {
    let healthy = false;
    serve({
      "GET /v1/connectors": () =>
        healthy
          ? json({ data: [] })
          : json({ reason: "store_unavailable", message: "Try again shortly." }, 503),
    });
    renderPage("/settings/integrations");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Try again shortly.");
    healthy = true;
    await userEvent.click(within(alert).getByRole("button", { name: "Retry loading apps" }));
    expect(await screen.findByRole("button", { name: "Team chat" })).toBeVisible();
  });
});

describe("Settings > Integrations > MCP servers", () => {
  it("lists custom servers and managed services, and opens the add dialog", async () => {
    serve({
      "GET /v1/connectors": json({ data: [tracker] }),
      "GET /v1/mcp-registry/services": registryOf([
        { id: "weather", auth: "none", connected: true },
      ]),
    });
    renderPage("/settings/integrations?tab=mcp");
    const active = (await screen.findByRole("heading", { name: "Active" })).parentElement!;
    expect(within(active).getByRole("button", { name: "Work tracker" })).toBeVisible();
    expect(within(active).getByRole("button", { name: "weather" })).toBeVisible();
    await userEvent.type(screen.getByRole("searchbox", { name: "Search MCP servers" }), "weather");
    expect(screen.queryByRole("button", { name: "Work tracker" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Add MCP server" }));
    expect(await screen.findByRole("dialog", { name: "Add MCP server" })).toBeVisible();
  });

  it("opens a managed service's details with its own account actions", async () => {
    serve({
      "GET /v1/mcp-registry/services": registryOf([
        { id: "notes-service", auth: "bearer", connected: false },
      ]),
    });
    renderPage("/settings/integrations?tab=mcp&item=notes-service", { isAdmin: false });
    await userEvent.click(await screen.findByRole("button", { name: "Add my key" }));
    expect(screen.getByLabelText("Key for notes-service")).toHaveAttribute("type", "password");
  });

  it("hides Add MCP server from members", async () => {
    serve({});
    renderPage("/settings/integrations?tab=mcp", { isAdmin: false });
    expect(
      await screen.findByText("No MCP servers yet. Ask a workspace admin to add one."),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Add MCP server" })).toBeNull();
  });
});

describe("Settings > Integrations > key form", () => {
  it("labels the key field", async () => {
    serve({
      "GET /v1/connectors": json({
        data: [{ ...tracker, id: "logs", title: "Logs", sign_in: "bearer" }],
      }),
    });
    renderPage("/settings/integrations?tab=mcp&item=logs");
    await userEvent.click(await screen.findByRole("button", { name: "Add my key" }));
    expect(screen.getByText("Key", { selector: "label" })).toBeVisible();
    expect(screen.getByLabelText("Key for Logs")).toHaveAttribute("type", "password");
  });
});

describe("Settings > Integrations > links from elsewhere", () => {
  it("leaves the outcome in a sign-in pop-up's URL for its opener to read", async () => {
    serve({});
    const url =
      "/settings/integrations?tab=apps&popup=1&connector=x&connector_oauth=error&reason=sign_in_expired";
    renderPage(url);
    expect(await screen.findByRole("alert")).toHaveTextContent("Sign-in expired. Connect again.");
    expect(where()).toBe(url);
  });

  it("opens an item on the tab that lists it when the link names the other tab", async () => {
    serve({ "GET /v1/connectors": json({ data: [app("tracker", "Work tracker", "notes")] }) });
    renderPage("/settings/integrations?tab=mcp&item=tracker");
    expect(await screen.findByRole("heading", { name: "Work tracker" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "Apps" })).toHaveAttribute("aria-selected", "true");
  });
});

describe("what Ask is worth", () => {
  it.each([
    ["/login", false],
    [null, true],
  ])("with sign-in at %s, warns that Ask is only a reminder: %s", async (loginUrl, warns) => {
    server.login_url = loginUrl;
    serve({ "GET /v1/connectors": json({ data: [app("notes", "Notes", notesTemplate.id)] }) });
    renderPage(`/settings/integrations?tab=apps&item=${notesTemplate.id}`);
    await screen.findByRole("heading", { name: "Tools" });
    expect(screen.queryAllByText(/Ask is only a reminder/)).toHaveLength(warns ? 1 : 0);
  });
});
