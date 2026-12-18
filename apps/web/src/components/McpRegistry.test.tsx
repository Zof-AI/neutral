import { MemoryRouter } from "react-router-dom";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { McpRegistryPicker } from "./McpRegistry";
import { authorizeRegistryService, registryRequest } from "@/lib/mcpRegistry";

vi.mock("@/lib/mcpRegistry", () => ({
  registryRequest: vi.fn(),
  authorizeRegistryService: vi.fn(),
}));

const service = {
  id: "tracker",
  title: "Work tracker",
  description: "Read work tickets",
  auth: "bearer",
  connected: false,
  tools: ["read_ticket"],
  connect_provider: "bearer",
};

beforeEach(() => {
  vi.resetAllMocks();
});

describe("MCP service selection", () => {
  it("keeps connector management in the desktop window", async () => {
    vi.stubGlobal("zofNeutralDesktop", { kind: "electron" });
    try {
      vi.mocked(registryRequest).mockResolvedValue({ data: [] });
      render(
        <MemoryRouter>
          <McpRegistryPicker attached={[]} onToggle={vi.fn()} busy={false} />
        </MemoryRouter>,
      );
      const link = await screen.findByRole("link", { name: "Manage MCP accounts" });
      expect(link.getAttribute("href")).toBe("/settings/integrations?tab=apps");
      expect(link.hasAttribute("target")).toBe(false);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("shows a ready-made app's logo, and a letter for any other server", async () => {
    vi.mocked(registryRequest).mockResolvedValue({
      data: [{ ...service, id: "chat", title: "Team chat", template_id: "slack" }, service],
    });
    const { container } = render(
      <McpRegistryPicker attached={[]} onToggle={vi.fn()} busy={false} />,
    );
    await screen.findByRole("switch", { name: "Team chat" });
    const logos = [...container.querySelectorAll("[data-integration-logo]")];
    expect(logos.map((logo) => logo.getAttribute("data-integration-logo"))).toEqual([
      "slack",
      "letter",
    ]);
  });

  it("shows selected services and toggles membership without disconnecting the account", async () => {
    vi.mocked(registryRequest).mockResolvedValue({
      data: [
        service,
        { ...service, id: "connected", title: "Connected tracker", connected: true },
        { ...service, id: "attached", title: "Attached tracker", connected: true },
      ],
    });
    const toggle = vi.fn();
    render(<McpRegistryPicker attached={["attached"]} onToggle={toggle} busy={false} />);
    const selected = await screen.findByRole("switch", { name: "Attached tracker" });
    expect(selected).toBeChecked();
    expect(screen.getByRole("switch", { name: "Work tracker" })).toBeDisabled();
    fireEvent.click(screen.getByRole("switch", { name: "Connected tracker" }));
    fireEvent.click(selected);
    expect(toggle.mock.calls).toEqual([
      ["connected", true],
      ["attached", false],
    ]);
    expect(registryRequest).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("link", { name: "Manage MCP accounts" })).toHaveAttribute(
      "href",
      "/settings/integrations?tab=apps",
    );
  });

  it("reports a sign-in starting and finishing to its owner", async () => {
    const oauth = { ...service, auth: "oauth" };
    vi.mocked(registryRequest).mockResolvedValueOnce({ data: [oauth] });
    let complete!: () => void;
    vi.mocked(authorizeRegistryService).mockReturnValue(
      new Promise<void>((resolve) => {
        complete = resolve;
      }),
    );
    const onAuthorizingChange = vi.fn();
    render(
      <McpRegistryPicker
        attached={[]}
        onToggle={vi.fn()}
        busy={false}
        onAuthorizingChange={onAuthorizingChange}
      />,
    );
    fireEvent.click(await screen.findByRole("switch", { name: "Work tracker" }));
    await waitFor(() => expect(onAuthorizingChange).toHaveBeenLastCalledWith(true));

    vi.mocked(registryRequest).mockResolvedValue({ data: [{ ...oauth, connected: true }] });
    complete();
    await waitFor(() => expect(onAuthorizingChange).toHaveBeenLastCalledWith(false));
  });

  it("reports the sign-in as over when its owner unmounts mid-popup", async () => {
    const oauth = { ...service, auth: "oauth" };
    vi.mocked(registryRequest).mockResolvedValue({ data: [oauth] });
    vi.mocked(authorizeRegistryService).mockReturnValue(new Promise<void>(() => {}));
    const onAuthorizingChange = vi.fn();
    const { unmount } = render(
      <McpRegistryPicker
        attached={[]}
        onToggle={vi.fn()}
        busy={false}
        onAuthorizingChange={onAuthorizingChange}
      />,
    );
    fireEvent.click(await screen.findByRole("switch", { name: "Work tracker" }));
    await waitFor(() => expect(onAuthorizingChange).toHaveBeenLastCalledWith(true));

    unmount();
    expect(onAuthorizingChange).toHaveBeenLastCalledWith(false);
  });

  it("finishes sign-in before enabling a service", async () => {
    const oauth = { ...service, auth: "oauth" };
    vi.mocked(registryRequest).mockResolvedValueOnce({ data: [oauth] });
    let complete!: () => void;
    vi.mocked(authorizeRegistryService).mockReturnValue(
      new Promise<void>((resolve) => {
        complete = resolve;
      }),
    );
    const toggle = vi.fn();
    render(<McpRegistryPicker attached={[]} onToggle={toggle} busy={false} />);
    fireEvent.click(await screen.findByRole("switch", { name: "Work tracker" }));
    expect(toggle).not.toHaveBeenCalled();
    expect(screen.getByRole("switch")).not.toBeChecked();
    expect(screen.getByRole("switch")).toBeDisabled();
    vi.mocked(registryRequest).mockResolvedValue({ data: [{ ...oauth, connected: true }] });
    complete();
    await waitFor(() => expect(toggle).toHaveBeenCalledWith("tracker", true));
  });

  it("keeps a service unchecked after OAuth cancellation and allows retry", async () => {
    vi.mocked(registryRequest).mockResolvedValue({ data: [{ ...service, auth: "oauth" }] });
    vi.mocked(authorizeRegistryService).mockRejectedValue(new Error("Sign-in cancelled"));
    const toggle = vi.fn();
    render(<McpRegistryPicker attached={[]} onToggle={toggle} busy={false} />);
    fireEvent.click(await screen.findByRole("switch", { name: "Work tracker" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Sign-in cancelled");
    expect(screen.getByRole("switch")).not.toBeChecked();
    expect(screen.getByRole("switch")).not.toBeDisabled();
    expect(toggle).not.toHaveBeenCalled();
  });

  it("reconnects an attached service without creating a duplicate attachment", async () => {
    const oauth = { ...service, auth: "oauth" };
    vi.mocked(registryRequest)
      .mockResolvedValueOnce({ data: [oauth] })
      .mockResolvedValue({ data: [{ ...oauth, connected: true }] });
    vi.mocked(authorizeRegistryService).mockResolvedValue();
    const toggle = vi.fn();
    render(<McpRegistryPicker attached={["tracker"]} onToggle={toggle} busy={false} />);
    fireEvent.click(await screen.findByRole("button", { name: "Reconnect" }));
    await screen.findByText("Connected");
    expect(toggle).not.toHaveBeenCalled();
  });

  it("allows removing disconnected or unavailable services and protects custom server names", async () => {
    vi.mocked(registryRequest).mockResolvedValue({
      data: [service, { ...service, id: "custom", title: "Custom conflict", connected: true }],
    });
    const toggle = vi.fn();
    render(
      <McpRegistryPicker
        attached={["tracker", "removed"]}
        reservedNames={["custom"]}
        onToggle={toggle}
        busy={false}
      />,
    );
    fireEvent.click(await screen.findByRole("switch", { name: "Work tracker" }));
    fireEvent.click(screen.getByRole("switch", { name: "removed" }));
    expect(toggle.mock.calls).toEqual([
      ["tracker", false],
      ["removed", false],
    ]);
    expect(screen.getByRole("switch", { name: "Custom conflict" })).toBeDisabled();
  });
});

it("asks for a Databricks workspace before connecting and selecting it", async () => {
  const databricks = { ...service, auth: "databricks", connect_provider: "databricks" };
  vi.mocked(registryRequest).mockResolvedValueOnce({ data: [databricks] });
  const toggle = vi.fn();
  render(<McpRegistryPicker attached={[]} onToggle={toggle} busy={false} />);
  fireEvent.click(await screen.findByRole("switch", { name: "Work tracker" }));
  expect(authorizeRegistryService).not.toHaveBeenCalled();
  expect(toggle).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Connect workspace" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Databricks workspace URL"), {
    target: { value: "https://workspace.example.test" },
  });
  vi.mocked(authorizeRegistryService).mockResolvedValue();
  vi.mocked(registryRequest).mockResolvedValue({ data: [{ ...databricks, connected: true }] });
  fireEvent.click(screen.getByRole("button", { name: "Connect workspace" }));
  await waitFor(() => expect(toggle).toHaveBeenCalledWith("tracker", true));
  expect(authorizeRegistryService).toHaveBeenCalledWith(
    databricks,
    expect.any(AbortSignal),
    "https://workspace.example.test",
  );
});

it("follows catalog cursors before showing the complete selection", async () => {
  vi.mocked(registryRequest)
    .mockResolvedValueOnce({ data: [service], next_cursor: "tracker" })
    .mockResolvedValueOnce({
      data: [{ ...service, id: "wiki", title: "Wiki", connected: true }],
      next_cursor: null,
    });
  const toggle = vi.fn();
  render(<McpRegistryPicker attached={[]} onToggle={toggle} busy={false} />);
  fireEvent.click(await screen.findByRole("switch", { name: "Wiki" }));
  expect(toggle).toHaveBeenCalledWith("wiki", true);
  expect(registryRequest).toHaveBeenNthCalledWith(2, "?after=tracker");
  expect(screen.getByRole("switch", { name: "Work tracker" })).toBeInTheDocument();
});
