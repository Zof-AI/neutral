import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import { fakeServer, json, notesTemplate, tracker } from "@/test/connectorsTestServer";
import { ConnectorsSettings } from "./ConnectorsSettings";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const registry = {
  "GET /v1/mcp-registry/services": json({
    data: [{ id: "tracker", auth: "oauth", connected: true }],
    next_cursor: null,
  }),
};

function serve(routes: Parameters<typeof fakeServer>[0]) {
  const server = fakeServer({ ...registry, ...routes });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  return server;
}

beforeEach(() => {
  vi.mocked(authenticatedFetch).mockReset();
  window.history.replaceState(null, "", "/settings/mcp");
});
afterEach(() => {
  vi.restoreAllMocks();
});

describe("Settings > Connectors", () => {
  it("renders health and badge", async () => {
    serve({
      "GET /v1/connectors": json({ data: [tracker] }),
      "GET /v1/connectors/templates": json({ data: [] }),
    });
    render(<ConnectorsSettings isAdmin />);
    const card = await screen.findByRole("region", { name: "Work tracker" });
    expect(within(card).getAllByText("Needs review").length).toBeGreaterThan(0);
    expect(within(card).getByText(/Last error: the server did not answer in time/i)).toBeVisible();
    expect(within(card).getByText(/Last success:/)).toBeVisible();
    expect(within(card).getByText("A key in the URL is set")).toBeVisible();
    expect(within(card).getByRole("button", { name: "Refresh tools" })).toBeEnabled();
    // The shown address never carries a query, and no secret is rendered.
    expect(card.textContent).not.toContain("?");
  });

  it("shows a stale tool list and a missing rule instead of a blank toggle", async () => {
    const stale = {
      ...tracker,
      health: { ...tracker.health, status: "unknown" as const, tools_stale: true },
      tools: [{ ...tracker.tools[0], workspace_rule: null, effective_rule: "block" as const }],
    };
    serve({
      "GET /v1/connectors": json({ data: [stale] }),
      "GET /v1/connectors/templates": json({ data: [] }),
    });
    render(<ConnectorsSettings isAdmin />);
    expect(await screen.findByText(/Tool list is stale/)).toBeVisible();
    expect(screen.getByText("No rule; set one")).toBeVisible();
  });

  it("admin can change a rule and sees it saved", async () => {
    let saved = false;
    const server = serve({
      "GET /v1/connectors": () =>
        json({
          data: [
            saved
              ? {
                  ...tracker,
                  tools: [
                    { ...tracker.tools[0] },
                    { ...tracker.tools[1], workspace_rule: "block" },
                  ],
                }
              : tracker,
          ],
        }),
      "GET /v1/connectors/templates": json({ data: [] }),
      "PUT /v1/connectors/tracker/tools/close_ticket/rule": () => {
        saved = true;
        return json({ connector_id: "tracker", tool: "close_ticket", rule: "block" });
      },
    });
    render(<ConnectorsSettings isAdmin />);
    const select = await screen.findByLabelText("Workspace rule for close_ticket");
    expect(select).toHaveValue("ask");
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

  it("member sees only stricter options", async () => {
    const member = { ...tracker, url_query_set: undefined };
    const server = serve({
      "GET /v1/connectors": json({ data: [member] }),
      "PUT /v1/connectors/tracker/tools/close_ticket/my-rule": json({ my_rule: "block" }),
    });
    render(<ConnectorsSettings isAdmin={false} />);
    const select = await screen.findByLabelText("My rule for close_ticket");
    const option = (name: string) =>
      within(select).getByRole("option", { name }) as HTMLOptionElement;
    expect(option("Allow").disabled).toBe(true);
    expect(option("Ask").disabled).toBe(false);
    expect(option("Block").disabled).toBe(false);
    // Members get no admin controls and never see the URL-key flag.
    expect(screen.queryByLabelText("Workspace rule for close_ticket")).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh tools" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add connector" })).toBeNull();
    expect(screen.queryByText("A key in the URL is set")).toBeNull();
    expect(screen.getByRole("button", { name: "Reconnect" })).toBeVisible();
    fireEvent.change(select, { target: { value: "block" } });
    await screen.findByText("Saved");
    expect(server.calls.map((c) => c.key)).toContain(
      "PUT /v1/connectors/tracker/tools/close_ticket/my-rule",
    );
  });

  it("a failed test shows the reason text", async () => {
    serve({
      "GET /v1/connectors": json({ data: [] }),
      "GET /v1/connectors/templates": json({ data: [notesTemplate] }),
      "POST /v1/connectors/check": json(
        {
          reason: "not_mcp",
          message: "The URL did not answer as an MCP server. Check the address.",
        },
        400,
      ),
    });
    render(<ConnectorsSettings isAdmin />);
    fireEvent.click(await screen.findByRole("button", { name: "Add connector" }));
    fireEvent.click(screen.getByRole("button", { name: "Add MCP server" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Docs" } });
    fireEvent.change(screen.getByLabelText("Server URL"), {
      target: { value: "https://mcp.example.com/mcp" },
    });
    const key = screen.getByLabelText("Token (optional)");
    expect(key).toHaveAttribute("type", "password");
    fireEvent.change(key, { target: { value: "example-key-value" } });
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The URL did not answer as an MCP server. Check the address.",
    );
    // The key is never echoed back into the page.
    expect(document.body.textContent).not.toContain("example-key-value");
  });

  it("503 shows retry message", async () => {
    let healthy = false;
    serve({
      "GET /v1/connectors": () =>
        healthy
          ? json({ data: [] })
          : json(
              {
                reason: "store_unavailable",
                message:
                  "The change could not be saved. Check the connector and try again shortly.",
              },
              503,
              { "Retry-After": "5" },
            ),
      "GET /v1/connectors/templates": json({ data: [] }),
    });
    render(<ConnectorsSettings isAdmin />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("try again shortly");
    healthy = true;
    fireEvent.click(within(alert).getByRole("button", { name: "Retry loading connectors" }));
    expect(await screen.findByText(/No connectors yet/)).toBeVisible();
  });

  it("adds a ready-made entry in one click and shows how it was verified", async () => {
    let added = false;
    const server = serve({
      "GET /v1/connectors": () =>
        json({
          data: added
            ? [{ ...tracker, id: "notes", title: "Notes", source: "template", tools: [] }]
            : [],
        }),
      "GET /v1/connectors/templates": json({ data: [notesTemplate] }),
      "POST /v1/connectors": () => {
        added = true;
        return json({ ...tracker, id: "notes", title: "Notes" }, 201);
      },
    });
    render(<ConnectorsSettings isAdmin />);
    fireEvent.click(await screen.findByRole("button", { name: "Add connector" }));
    expect(await screen.findByText("Verified by probe, sign-in pending")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Add Notes" }));
    expect(await screen.findByRole("region", { name: "Notes" })).toBeVisible();
    expect(server.calls).toContainEqual({
      key: "POST /v1/connectors",
      body: { template_id: "notes" },
    });
  });

  it("refresh failure says what happened and what to do", async () => {
    serve({
      "GET /v1/connectors": json({ data: [tracker] }),
      "GET /v1/connectors/templates": json({ data: [] }),
      "POST /v1/connectors/tracker/refresh": json(
        {
          reason: "not_connected",
          message: "Connect your account for this connector, or set a shared key, then refresh.",
        },
        400,
      ),
    });
    render(<ConnectorsSettings isAdmin />);
    fireEvent.click(await screen.findByRole("button", { name: "Refresh tools" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Connect your account for this connector, or set a shared key, then refresh.",
    );
  });

  it("starts the member's own sign-in through the connector route", async () => {
    const server = serve({
      "GET /v1/mcp-registry/services": json({
        data: [{ id: "tracker", auth: "oauth", connected: false }],
      }),
      "GET /v1/connectors": json({ data: [{ ...tracker, url_query_set: undefined }] }),
      "POST /v1/connectors/tracker/connect": json({
        authorize_url: "https://auth.example.com/authorize?state=x",
      }),
    });
    const assign = vi.fn();
    render(<ConnectorsSettings isAdmin={false} navigate={assign} />);
    fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
    await waitFor(() =>
      expect(assign).toHaveBeenCalledWith(expect.stringContaining("auth.example")),
    );
    expect(server.calls).toContainEqual({
      key: "POST /v1/connectors/tracker/connect",
      body: { return_to: "/settings/mcp" },
    });
  });

  it("explains a failed sign-in callback", async () => {
    window.history.replaceState(
      null,
      "",
      "/settings/mcp?connector=tracker&connector_oauth=error&reason=sign_in_expired",
    );
    serve({ "GET /v1/connectors": json({ data: [] }) });
    render(<ConnectorsSettings isAdmin={false} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/Sign-in expired/);
  });

  it.each([
    ["unauthenticated", /signed in to Zof Neutral at another address/],
    ["sign_in_cancelled", /Sign-in was cancelled/],
    ["wrong_user", /another Zof Neutral account/],
  ])("explains a %s callback in plain words", async (reason, text) => {
    window.history.replaceState(
      null,
      "",
      `/settings/mcp?connector=tracker&connector_oauth=error&reason=${reason}`,
    );
    serve({ "GET /v1/connectors": json({ data: [] }) });
    render(<ConnectorsSettings isAdmin={false} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
  });

  it("shows an unreadable connector as blocked with what to do", async () => {
    serve({
      "GET /v1/connectors": json({
        data: [
          {
            id: "old",
            unreadable: true,
            reason: "connector_unreadable",
            message: "This connector was saved in a format this server cannot read.",
          },
        ],
      }),
      "GET /v1/connectors/templates": json({ data: [] }),
    });
    render(<ConnectorsSettings isAdmin />);
    expect(await screen.findByText(/cannot read/)).toBeVisible();
  });
});
