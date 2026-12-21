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

const mockServerInfo = vi.hoisted(() => ({ login_url: "/login" as string | null }));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => mockServerInfo }));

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
      body: { template_id: "slack", reuse_existing: true },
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
        { reason: "oauth_discovery_unreachable", message: "The server's sign-in settings…" },
        503,
      ),
    });
    renderPage("/settings/integrations?tab=apps&item=template%3Aslack");
    const details = await screen.findByRole("dialog", { name: "Team chat" });
    await userEvent.click(within(details).getByRole("button", { name: "Connect" }));
    await waitFor(() => expect(where()).toBe("/settings/integrations?tab=apps&item=slack"));
    const dialog = await screen.findByRole("dialog", { name: "Team chat" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Team chat couldn't be reached. Try again in a moment.",
    );
  });

  it("shows why a Connect failed on that app's card, in plain words", async () => {
    serve({
      "POST /v1/connectors": json(
        { reason: "egress_refused", message: "That address is outside the allowed network." },
        400,
      ),
    });
    renderPage("/settings/integrations");
    const card = (await screen.findByRole("button", { name: "Notes" })).closest("li")!;
    await userEvent.click(within(card).getByRole("button", { name: "Connect" }));
    expect(await within(card).findByRole("alert")).toHaveTextContent(
      "Neutral isn't allowed to reach Notes.",
    );
    expect(screen.getAllByRole("alert")).toHaveLength(1);
  });

  it("sets a whole group at once, and one tool by its human name", async () => {
    let tools = [...tracker.tools, { ...tracker.tools[0]!, name: "list_tickets" }];
    const server = serve({
      "GET /v1/mcp-registry/services": registryOf([
        { id: "tracker", auth: "oauth", connected: true },
      ]),
      "GET /v1/connectors": () =>
        json({ data: [app("tracker", "Work tracker", "notes", { tools })] }),
      "PUT /v1/connectors/tracker/rules": () => {
        tools = tools.map((t) => (t.risk === "read" ? { ...t, workspace_rule: "ask" } : t));
        return json({});
      },
      "PUT /v1/connectors/tracker/tools/close_ticket/rule": () => {
        tools = tools.map((t) =>
          t.name === "close_ticket" ? { ...t, workspace_rule: "block" } : t,
        );
        return json({});
      },
    });
    renderPage("/settings/integrations");
    await userEvent.click(await screen.findByRole("button", { name: "Work tracker" }));
    expect(where()).toBe("/settings/integrations?tab=apps&item=tracker");
    const dialog = await screen.findByRole("dialog", { name: "Work tracker" });
    expect(within(dialog).getByText("Applies to everyone here.")).toBeVisible();
    // Collapsed at first: only the groups show.
    expect(within(dialog).queryByText("Read ticket")).toBeNull();
    const look = within(dialog).getByRole("radiogroup", { name: "Everything under Can look" });
    await userEvent.click(within(look).getByRole("radio", { name: "Ask first" }));
    await waitFor(() =>
      expect(within(look).getByRole("radio", { name: "Ask first" })).toBeChecked(),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: /Can change/ }));
    expect(within(dialog).getByText("close_ticket")).toBeVisible();
    const close = within(dialog).getByRole("radiogroup", { name: "Close ticket" });
    await userEvent.click(within(close).getByRole("radio", { name: "Block" }));
    await waitFor(() => expect(within(close).getByRole("radio", { name: "Block" })).toBeChecked());
    expect(server.calls.filter((c) => c.key.startsWith("PUT")).map((c) => c.body)).toEqual([
      { rules: { read_ticket: "ask", list_tickets: "ask" } },
      { rule: "block" },
    ]);
  });

  it("previews what an app can do before it is connected, with nothing to set", async () => {
    serve({});
    renderPage("/settings/integrations?tab=apps&item=template%3Aslack");
    const dialog = await screen.findByRole("dialog", { name: "Team chat" });
    expect(within(dialog).getByText("You can set these after connecting.")).toBeVisible();
    expect(within(dialog).queryByRole("radio")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Refresh tools" })).toBeNull();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(within(dialog).getByRole("link", { name: "Docs" })).toHaveAttribute(
      "href",
      "https://docs.example.com/mcp",
    );
  });

  it("offers Disconnect in the menu of a connected app", async () => {
    const server = serve({
      "GET /v1/mcp-registry/services": registryOf([
        { id: "tracker", auth: "oauth", connected: true },
      ]),
      "GET /v1/connectors": json({ data: [app("tracker", "Work tracker", "notes")] }),
      "DELETE /v1/mcp-registry/services/tracker/connection": json({ connected: false }),
    });
    renderPage("/settings/integrations?tab=apps&item=tracker");
    const dialog = await screen.findByRole("dialog", { name: "Work tracker" });
    expect(within(dialog).getByText("Connected")).toBeVisible();
    expect(within(dialog).queryByRole("button", { name: "Connect" })).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Disconnect" }));
    await waitFor(() =>
      expect(server.calls.map((c) => c.key)).toContain(
        "DELETE /v1/mcp-registry/services/tracker/connection",
      ),
    );
  });

  it("closes the details on Escape and gives focus back to the card", async () => {
    serve({ "GET /v1/connectors": json({ data: [app("tracker", "Work tracker", "notes")] }) });
    renderPage("/settings/integrations");
    await userEvent.click(await screen.findByRole("button", { name: "Work tracker" }));
    await screen.findByRole("dialog", { name: "Work tracker" });
    await userEvent.keyboard("{Escape}");
    expect(where()).toBe("/settings/integrations?tab=apps");
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Work tracker" })).toHaveFocus());
  });

  it("lets a member be stricter for themselves and undo it, never looser than the admin", async () => {
    let mine: string | null = null;
    const server = serve({
      "GET /v1/mcp-registry/services": registryOf([
        { id: "tracker", auth: "oauth", connected: true },
      ]),
      // The admin's limit for close_ticket is ask.
      "GET /v1/connectors": () =>
        json({
          data: [
            app("tracker", "Work tracker", "notes", {
              tools: tracker.tools.map((tool) =>
                tool.name === "close_ticket" && mine !== null
                  ? { ...tool, my_rule: mine, effective_rule: mine as "ask" | "block" }
                  : tool,
              ),
            }),
          ],
        }),
      "PUT /v1/connectors/tracker/tools/close_ticket/my-rule": (init) => {
        mine = (JSON.parse(String(init?.body)) as { rule: string }).rule;
        return json({});
      },
    });
    renderPage("/settings/integrations?tab=apps&item=tracker", { isAdmin: false });
    const dialog = await screen.findByRole("dialog", { name: "Work tracker" });
    expect(within(dialog).getByText("Only for you. Your admin sets the limit.")).toBeVisible();
    await userEvent.click(within(dialog).getByRole("button", { name: /Can change/ }));
    expect(within(dialog).getByText("Admin's limit: Ask", { selector: "p" })).toBeVisible();
    const close = within(dialog).getByRole("radiogroup", { name: "Close ticket" });
    expect(within(close).getByRole("radio", { name: "Allow" })).toBeDisabled();
    for (const rule of ["Block", "Ask"]) {
      // oxlint-disable-next-line no-await-in-loop -- one choice after the other
      await userEvent.click(within(close).getByRole("radio", { name: rule }));
      // oxlint-disable-next-line no-await-in-loop -- saved before the next
      await waitFor(() => expect(within(close).getByRole("radio", { name: rule })).toBeChecked());
    }
    expect(server.calls.filter((c) => c.key.startsWith("PUT"))).toEqual([
      { key: "PUT /v1/connectors/tracker/tools/close_ticket/my-rule", body: { rule: "block" } },
      { key: "PUT /v1/connectors/tracker/tools/close_ticket/my-rule", body: { rule: "ask" } },
    ]);
    expect(within(dialog).queryByRole("button", { name: "Refresh tools" })).toBeNull();
  });

  it("explains a failed sign-in on the app it was for, and clears its markers", async () => {
    serve({ "GET /v1/connectors": json({ data: [app("x", "Work tracker", "notes")] }) });
    renderPage(
      "/settings/integrations?tab=apps&item=x&connector=x&connector_oauth=error&reason=sign_in_expired&mcp-y=error",
    );
    const dialog = await screen.findByRole("dialog", { name: "Work tracker" });
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Sign-in expired. Connect again.");
    await waitFor(() => expect(where()).toBe("/settings/integrations?tab=apps&item=x"));
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Sign-in expired. Connect again.");
  });

  it("shows a sign-in result that names no listed app at the top of the page", async () => {
    serve({});
    renderPage("/settings/integrations?tab=apps&connector_oauth=error&reason=invalid_state");
    expect(await screen.findByRole("alert")).toHaveTextContent("That sign-in didn't match");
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
    await userEvent.click(await screen.findByRole("button", { name: "Connect" }));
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
    await userEvent.click(await screen.findByRole("button", { name: "Connect" }));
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
    expect(await screen.findByRole("dialog", { name: "Work tracker" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "Apps", hidden: true })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });
});

describe("Settings > Integrations > apps an admin must set up", () => {
  const setupTemplate: ConnectorTemplate = {
    ...chatTemplate,
    needs_setup: true,
    setup: {
      app_url: "https://chat.example.com/apps?new_app=1",
      steps: ["Create the app.", "Install it.", "Copy the keys."],
      scopes: ["search:read", "users:read"],
      requires_https: true,
    },
  };
  const REDIRECT = "https://neutral.example.com/v1/connectors/oauth/callback";

  function serveSetup(routes: Parameters<typeof serve>[0] = {}, redirect = REDIRECT) {
    return serve({
      "GET /v1/connectors": json({ data: [], oauth_redirect_uri: redirect }),
      "GET /v1/connectors/templates": json({ data: [notesTemplate, setupTemplate] }),
      ...routes,
    });
  }

  async function openSetup() {
    const card = (await screen.findByRole("button", { name: "Team chat" })).closest("li")!;
    expect(within(card).queryByRole("button", { name: "Connect" })).toBeNull();
    await userEvent.click(within(card).getByRole("button", { name: "Set up" }));
    return screen.findByRole("dialog", { name: "Set up Team chat" });
  }

  async function fill(dialog: HTMLElement) {
    await userEvent.type(within(dialog).getByLabelText("Client ID for Team chat"), "app-1");
    await userEvent.type(within(dialog).getByLabelText("Client secret for Team chat"), "s3cret");
  }

  it("walks an admin through the steps, tests, saves, then signs them in", async () => {
    const server = serveSetup({
      "POST /v1/connectors/oauth-client/check": json({ accepted: true }),
      "POST /v1/connectors": json(app("slack", "Team chat", "slack"), 201),
      "PUT /v1/connectors/slack/oauth-client": json({ oauth_client: "set" }),
      "POST /v1/connectors/slack/connect": json({ authorize_url: "https://chat.example.com/go" }),
    });
    const navigate = vi.fn();
    renderPage("/settings/integrations", { navigate });
    const dialog = await openSetup();
    expect(within(dialog).getAllByRole("listitem")).toHaveLength(3);
    // The steps come first, so focus starts there rather than scrolling past them.
    expect(within(dialog).getByRole("link", { name: "Open the provider's page" })).toHaveFocus();
    expect(within(dialog).getByRole("link", { name: "Open the provider's page" })).toHaveAttribute(
      "href",
      "https://chat.example.com/apps?new_app=1",
    );
    expect(within(dialog).getByText(REDIRECT)).not.toBeVisible();
    await userEvent.click(within(dialog).getByText("Need to enter these by hand?"));
    expect(within(dialog).getByText(REDIRECT)).toBeVisible();
    expect(within(dialog).queryByText(/asks for an https address/)).toBeNull();
    expect(within(dialog).getByText("search:read, users:read")).toBeVisible();
    expect(within(dialog).getByLabelText("Client secret for Team chat")).toHaveAttribute(
      "type",
      "password",
    );
    const save = within(dialog).getByRole("button", { name: "Save and sign in" });
    expect(save).toBeDisabled();
    await fill(dialog);
    await userEvent.click(within(dialog).getByRole("button", { name: "Test" }));
    expect(await within(dialog).findByText("Team chat accepted these")).toBeVisible();
    await userEvent.click(save);
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("https://chat.example.com/go"));
    expect(server.calls.filter((c) => !c.key.startsWith("GET"))).toEqual([
      {
        key: "POST /v1/connectors/oauth-client/check",
        body: { template_id: "slack", client_id: "app-1", client_secret: "s3cret" },
      },
      { key: "POST /v1/connectors", body: { template_id: "slack", reuse_existing: true } },
      {
        key: "PUT /v1/connectors/slack/oauth-client",
        body: { client_id: "app-1", client_secret: "s3cret" },
      },
      {
        key: "POST /v1/connectors/slack/connect",
        body: { return_to: "/settings/integrations?tab=apps&item=slack" },
      },
    ]);
  });

  it("says which of the two values is wrong, and saves nothing", async () => {
    serveSetup({
      "POST /v1/connectors/oauth-client/check": json(
        { reason: "client_secret_rejected", message: "The client secret is not right." },
        400,
      ),
    });
    renderPage("/settings/integrations");
    const dialog = await openSetup();
    await fill(dialog);
    await userEvent.click(within(dialog).getByRole("button", { name: "Test" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Team chat didn't accept this client secret.",
    );
    expect(within(dialog).getByRole("button", { name: "Save and sign in" })).toBeDisabled();
  });

  it("does not add the app twice when saving is retried", async () => {
    let tries = 0;
    const server = serveSetup({
      "POST /v1/connectors/oauth-client/check": json({ accepted: true }),
      "POST /v1/connectors": json(app("slack", "Team chat", "slack"), 201),
      "PUT /v1/connectors/slack/oauth-client": () => {
        tries += 1;
        return tries === 1
          ? json({ reason: "store_unavailable", message: "Not saved." }, 503)
          : json({ oauth_client: "set" });
      },
      "POST /v1/connectors/slack/connect": json({ authorize_url: "https://chat.example.com/go" }),
    });
    const navigate = vi.fn();
    renderPage("/settings/integrations", { navigate });
    const dialog = await openSetup();
    await fill(dialog);
    await userEvent.click(within(dialog).getByRole("button", { name: "Test" }));
    await within(dialog).findByText("Team chat accepted these");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save and sign in" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Not saved.");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save and sign in" }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(server.calls.filter((c) => c.key === "POST /v1/connectors")).toHaveLength(1);
  });

  it("offers Connect after a save whose sign-in did not start", async () => {
    let needsSetup = true;
    serveSetup({
      "GET /v1/connectors": () =>
        json({
          data: [app("slack", "Team chat", "slack", { needs_setup: needsSetup })],
          oauth_redirect_uri: REDIRECT,
        }),
      "POST /v1/connectors/oauth-client/check": json({ accepted: false }),
      "PUT /v1/connectors/slack/oauth-client": () => {
        needsSetup = false;
        return json({});
      },
      "POST /v1/connectors/slack/connect": json(
        { reason: "oauth_discovery_unreachable", message: "Try again." },
        503,
      ),
    });
    renderPage("/settings/integrations");
    const dialog = await openSetup();
    await fill(dialog);
    await userEvent.click(within(dialog).getByRole("button", { name: "Test" }));
    // An unclear answer says so, and still lets the admin go on.
    expect(await within(dialog).findByText(/couldn't confirm these/)).toBeVisible();
    await userEvent.click(within(dialog).getByRole("button", { name: "Save and sign in" }));
    expect(await within(dialog).findByText(/is set up, but sign-in didn't start/)).toBeVisible();
    await userEvent.click(within(dialog).getByRole("button", { name: "Done" }));
    const card = (await screen.findByRole("button", { name: "Team chat" })).closest("li")!;
    expect(await within(card).findByRole("button", { name: "Connect" })).toBeEnabled();
    expect(within(card).queryByRole("button", { name: "Set up" })).toBeNull();
  });

  it("lets a custom server's app have no secret", async () => {
    const server = serve({
      "GET /v1/connectors": json({
        data: [{ ...tracker, needs_setup: true }],
        oauth_redirect_uri: REDIRECT,
      }),
      "POST /v1/connectors/oauth-client/check": json({ accepted: true }),
      "PUT /v1/connectors/tracker/oauth-client": json({}),
      "POST /v1/connectors/tracker/connect": json({ authorize_url: "https://auth.example.com/a" }),
    });
    const navigate = vi.fn();
    renderPage("/settings/integrations?tab=mcp&item=tracker", { navigate });
    await userEvent.click(await screen.findByRole("button", { name: "Set up" }));
    const dialog = await screen.findByRole("dialog", { name: "Set up Work tracker" });
    expect(within(dialog).getByText(REDIRECT)).toBeVisible();
    await userEvent.type(within(dialog).getByLabelText("Client ID for Work tracker"), "app-1");
    await userEvent.click(within(dialog).getByRole("button", { name: "Test" }));
    await within(dialog).findByText("Work tracker accepted these");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save and sign in" }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("https://auth.example.com/a"));
    expect(server.calls).toContainEqual({
      key: "PUT /v1/connectors/tracker/oauth-client",
      body: { client_id: "app-1" },
    });
  });

  it("returns focus to the details when the steps are cancelled", async () => {
    serveSetup();
    renderPage("/settings/integrations?tab=apps&item=template%3Aslack");
    await userEvent.click(await screen.findByRole("button", { name: "Set up" }));
    await screen.findByRole("dialog", { name: "Set up Team chat" });
    await userEvent.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.getByRole("dialog", { name: "Team chat" })).toContainElement(
        document.activeElement as HTMLElement,
      ),
    );
  });

  it("warns when the provider needs https and this address is http", async () => {
    serveSetup({}, "http://127.0.0.1:6767/v1/connectors/oauth/callback");
    renderPage("/settings/integrations");
    const dialog = await openSetup();
    const warning = within(dialog).getByText(/This one is http:\/\/127\.0\.0\.1:6767/);
    const steps = within(dialog).getByRole("list");
    expect(warning.compareDocumentPosition(steps)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(
      within(dialog).getByRole("link", { name: "How to use an https address" }),
    ).toHaveAttribute("href", "https://github.com/Zof-AI/zof-neutral#set-up-slack");
  });

  it("tells a member to wait for their admin instead of failing after a click", async () => {
    serveSetup({
      "GET /v1/connectors": json({
        data: [app("slack", "Team chat", "slack", { needs_setup: true })],
      }),
    });
    renderPage("/settings/integrations", { isAdmin: false });
    const card = (await screen.findByRole("button", { name: "Team chat" })).closest("li")!;
    expect(within(card).getByRole("button", { name: "Connect" })).toBeDisabled();
    expect(within(card).getByText("Your admin needs to set up Team chat first")).toBeVisible();
    await userEvent.click(within(card).getByRole("button", { name: "Team chat" }));
    const dialog = await screen.findByRole("dialog", { name: "Team chat" });
    expect(within(dialog).getByRole("button", { name: "Connect" })).toBeDisabled();
    expect(within(dialog).getByText("Your admin needs to set up Team chat first")).toBeVisible();
  });
});

describe("what Ask is worth", () => {
  it.each([
    ["/login", false],
    [null, true],
  ])("with sign-in at %s, warns that Ask is only a reminder: %s", async (loginUrl, warns) => {
    mockServerInfo.login_url = loginUrl;
    serve({ "GET /v1/connectors": json({ data: [app("notes", "Notes", notesTemplate.id)] }) });
    renderPage(`/settings/integrations?tab=apps&item=${notesTemplate.id}`);
    await screen.findByRole("heading", { name: "What agents can do" });
    expect(screen.queryAllByText(/Ask is only a reminder/)).toHaveLength(warns ? 1 : 0);
  });
});
