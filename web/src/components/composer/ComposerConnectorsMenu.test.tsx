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
      mcp_servers: attached.map((name) => ({ name, transport: "registry" })),
      mcp_registry_editable: editable,
    }),
  );
}

let attached: string[];
let mutation: (url: string, init?: RequestInit) => Response | Promise<Response>;

beforeEach(() => {
  vi.resetAllMocks();
  attached = [];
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

function renderMenu(canEdit = true, info = withConnectors) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <CapabilitiesContext.Provider value={info}>
      <QueryClientProvider client={client}>
        <ComposerConnectorsMenu sessionId="s1" canEdit={canEdit} />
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
    expect(screen.getByText("Changes apply from your next message.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Manage connectors" })).toHaveAttribute(
      "href",
      "/settings/mcp",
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
