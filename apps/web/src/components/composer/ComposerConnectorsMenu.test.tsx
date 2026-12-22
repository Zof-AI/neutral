import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ComposerConnectorsMenu } from "./ComposerConnectorsMenu";
import { authenticatedFetch } from "@/lib/identity";
import { registryRequest } from "@/lib/mcpRegistry";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/lib/mcpRegistry", () => ({
  registryRequest: vi.fn(),
  authorizeRegistryService: vi.fn(),
}));

const services = [
  {
    id: "tracker",
    title: "Work tracker",
    description: "Read work tickets",
    auth: "none",
    connected: true,
    tools: ["read_ticket"],
    connect_provider: "",
  },
  {
    id: "docs",
    title: "Team docs",
    description: "Search docs",
    auth: "oauth",
    connected: false,
    tools: ["search"],
    connect_provider: "docs",
  },
];

function agentResponse(attached: string[], editable = true) {
  return new Response(
    JSON.stringify({
      id: "agent-1",
      object: "agent",
      name: "assistant",
      mcp_servers: [...customServers, ...attached.map((name) => ({ name, transport: "registry" }))],
      mcp_registry_editable: editable,
    }),
  );
}

let attached: string[];
let customServers: { name: string; transport: string }[];
let mutation: (url: string, init?: RequestInit) => Response | Promise<Response>;

beforeEach(() => {
  vi.resetAllMocks();
  attached = [];
  customServers = [];
  mutation = () => new Response(null, { status: 204 });
  vi.mocked(registryRequest).mockResolvedValue({ data: services });
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = String(input);
    if (url === "/v1/sessions/s1/agent") return agentResponse(attached);
    return mutation(url, init);
  });
});

const withConnectors = { enabled_connections: ["mcp"] } as ServerInfo;
const withoutConnectors = { enabled_connections: ["github"] } as ServerInfo;

function renderMenu(canEdit = true, info = withConnectors, disabled = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <CapabilitiesContext.Provider value={info}>
      <QueryClientProvider client={client}>
        <ComposerConnectorsMenu sessionId="s1" canEdit={canEdit} disabled={disabled} />
      </QueryClientProvider>
    </CapabilitiesContext.Provider>,
  );
}

async function openMenu(count: number) {
  const trigger = await screen.findByRole("button", { name: `Connectors: ${count} on` });
  fireEvent.click(trigger);
  return screen.findByRole("switch", { name: "Work tracker" });
}

describe("ComposerConnectorsMenu", () => {
  it("is hidden unless the server offers connectors", () => {
    renderMenu(true, withoutConnectors);
    expect(screen.queryByTestId("composer-connectors-chip")).toBeNull();
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("shows the session's connectors as on, with sign-in hints and a settings link", async () => {
    attached = ["tracker"];
    renderMenu();
    const tracker = await openMenu(1);
    expect(tracker).toBeChecked();
    expect(screen.getByRole("switch", { name: "Team docs" })).not.toBeChecked();
    expect(screen.getByText("Needs sign-in")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Changes apply from the agents' next reply, including agents you add later.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Manage connectors" })).toHaveAttribute(
      "href",
      "/settings/integrations?tab=apps",
    );
  });

  it("turns a connector on for this session", async () => {
    renderMenu();
    const tracker = await openMenu(0);
    attached = ["tracker"];
    fireEvent.click(tracker);
    await waitFor(() => expect(tracker).toBeChecked());
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/s1/agent/mcp-servers",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ name: "tracker", transport: "registry" }),
      }),
    );
    expect(await screen.findByRole("button", { name: "Connectors: 1 on" })).toBeInTheDocument();
  });

  it("turns a connector off for this session", async () => {
    attached = ["tracker"];
    renderMenu();
    const tracker = await openMenu(1);
    attached = [];
    fireEvent.click(tracker);
    await waitFor(() => expect(tracker).not.toBeChecked());
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/s1/agent/mcp-servers/tracker",
      expect.objectContaining({ method: "DELETE" }),
    );
  });

  it("shows the change at once and rolls it back with a plain message when it fails", async () => {
    let fail!: (response: Response) => void;
    mutation = () =>
      new Promise<Response>((resolve) => {
        fail = resolve;
      });
    renderMenu();
    const tracker = await openMenu(0);
    fireEvent.click(tracker);
    await waitFor(() => expect(tracker).toBeChecked());
    fail(new Response(JSON.stringify({ detail: "internal" }), { status: 500 }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't turn on Work tracker. Please try again.",
    );
    await waitFor(() => expect(tracker).not.toBeChecked());
  });

  it("shows a connector whose name a custom server already uses as unavailable", async () => {
    customServers = [{ name: "tracker", transport: "http" }];
    renderMenu();
    const tracker = await openMenu(0);
    expect(tracker).toBeDisabled();
    expect(screen.getByText("A custom server already uses this name")).toBeInTheDocument();
  });

  it("keeps the switches off until the session's connectors load", async () => {
    let loadAgent!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          loadAgent = resolve;
        }),
    );
    renderMenu();
    const tracker = await openMenu(0);
    expect(tracker).toBeDisabled();
    loadAgent(agentResponse([]));
    await waitFor(() => expect(tracker).toBeEnabled());
  });

  it("says plainly when the session's connectors can't load", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response("{}", { status: 500 }));
    renderMenu();
    const tracker = await openMenu(0);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load this session's connectors. Close and reopen to try again.",
    );
    expect(tracker).toBeDisabled();
    vi.mocked(authenticatedFetch).mockImplementation(async () => agentResponse([]));
    const trigger = screen.getByRole("button", { name: "Connectors: 0 on" });
    fireEvent.click(trigger);
    await waitFor(() => expect(screen.queryByTestId("composer-connectors-menu")).toBeNull());
    fireEvent.click(trigger);
    await waitFor(() => expect(screen.getByRole("switch", { name: "Work tracker" })).toBeEnabled());
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("disables only the row being changed", async () => {
    mutation = () => new Promise<Response>(() => {});
    renderMenu();
    const tracker = await openMenu(0);
    fireEvent.click(tracker);
    await waitFor(() => expect(tracker).toBeDisabled());
    expect(screen.getByRole("switch", { name: "Team docs" })).toBeEnabled();
  });

  it("explains a connector this session can't use", async () => {
    mutation = () => new Response(JSON.stringify({ detail: "sub-agent" }), { status: 400 });
    renderMenu();
    fireEvent.click(await openMenu(0));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't turn on Work tracker. This session can't use it.",
    );
  });

  it("clears an old error when the menu opens again", async () => {
    mutation = () => new Response("{}", { status: 500 });
    renderMenu();
    fireEvent.click(await openMenu(0));
    await screen.findByRole("alert");
    const trigger = screen.getByRole("button", { name: "Connectors: 0 on" });
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("composer-connectors-menu")).toBeNull());
    fireEvent.click(trigger);
    await screen.findByRole("switch", { name: "Work tracker" });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("is read-only when the server says the caller can't change connectors", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async () => agentResponse(["tracker"], false));
    renderMenu();
    expect(await openMenu(1)).toBeDisabled();
  });

  it("is read-only for a viewer", async () => {
    attached = ["tracker"];
    renderMenu(false);
    const tracker = await openMenu(1);
    expect(tracker).toBeDisabled();
    expect(screen.getByText("Only the session owner can change connectors.")).toBeInTheDocument();
  });

  it("is disabled in a view-only session but still counts what is on", async () => {
    attached = ["tracker"];
    renderMenu(false, withConnectors, true);
    const chip = await screen.findByRole("button", { name: "Connectors: 1 on" });
    expect(chip).toBeDisabled();
    await userEvent.click(chip);
    expect(screen.queryByTestId("composer-connectors-menu")).toBeNull();
  });

  it("works from the keyboard and closes on Escape", async () => {
    const user = userEvent.setup();
    renderMenu();
    const trigger = await screen.findByRole("button", { name: "Connectors: 0 on" });
    trigger.focus();
    await user.keyboard("{Enter}");
    const tracker = await screen.findByRole("switch", { name: "Work tracker" });
    tracker.focus();
    attached = ["tracker"];
    await user.keyboard(" ");
    await waitFor(() => expect(tracker).toBeChecked());
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("composer-connectors-menu")).toBeNull());
  });
});
