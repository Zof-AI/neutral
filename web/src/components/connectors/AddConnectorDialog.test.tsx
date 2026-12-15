import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import { fakeServer, json, notesTemplate, tracker } from "@/test/connectorsTestServer";
import { AddConnectorDialog } from "./AddConnectorDialog";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

beforeEach(() => vi.mocked(authenticatedFetch).mockReset());

const FOUND = {
  url: "https://mcp.example.com/mcp",
  transport: "streamable_http",
  sign_in: "none",
  server_name: "Docs server",
  tools: [
    { name: "search", title: "Search docs", risk: "read", default_rule: "ask" },
    { name: "drop", title: null, risk: "destructive", default_rule: "block" },
  ],
  tool_count: 2,
};

async function openServerForm() {
  await userEvent.click(screen.getByRole("button", { name: "Add MCP server" }));
  await userEvent.type(screen.getByLabelText("Name"), "Docs");
  await userEvent.type(
    screen.getByLabelText("Server URL"),
    " https://mcp.example.com/mcp?token=x ",
  );
}

it("tests an MCP server, shows what it found, then adds it and closes", async () => {
  const server = fakeServer({
    "POST /v1/connectors/check": json(FOUND),
    "POST /v1/connectors": json({ ...tracker, sign_in: "none" }, 201),
  });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  const onAdded = vi.fn(async () => {});
  const onOpenChange = vi.fn();
  render(
    <AddConnectorDialog
      open
      templates={[notesTemplate]}
      onOpenChange={onOpenChange}
      onAdded={onAdded}
    />,
  );
  expect(screen.getByText("Verified by probe, sign-in pending")).toBeVisible();
  await openServerForm();
  expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  const found = await screen.findByRole("region", { name: "What was found" });
  expect(found).toHaveTextContent("Docs server");
  expect(found).toHaveTextContent("None needed");
  expect(found).toHaveTextContent("Read-only · 1");
  expect(found).toHaveTextContent("Makes changes · 1");
  await userEvent.click(screen.getByRole("button", { name: "Add" }));
  await vi.waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  expect(onAdded).toHaveBeenCalled();
  expect(server.calls.map((c) => c.body)).toEqual([
    { url: "https://mcp.example.com/mcp?token=x" },
    { title: "Docs", url: "https://mcp.example.com/mcp?token=x" },
  ]);
});

it("offers Connect after adding a server that signs in with OAuth", async () => {
  const server = fakeServer({
    "POST /v1/connectors/check": json({ ...FOUND, sign_in: "oauth", tools: [], tool_count: 0 }),
    "POST /v1/connectors": json(tracker, 201),
    "POST /v1/connectors/tracker/connect": json({
      authorize_url: "https://auth.example.com/authorize",
    }),
  });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  const navigate = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <AddConnectorDialog
      open
      templates={[]}
      onOpenChange={onOpenChange}
      onAdded={vi.fn(async () => {})}
      navigate={navigate}
    />,
  );
  await openServerForm();
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  expect(await screen.findByText("You'll sign in after adding")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Add" }));
  expect(await screen.findByRole("status")).toHaveTextContent(
    "Work tracker was added. Sign in to list its tools.",
  );
  expect(onOpenChange).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Connect" }));
  await vi.waitFor(() =>
    expect(navigate).toHaveBeenCalledWith("https://auth.example.com/authorize"),
  );
});

it("explains a failed test in plain words and never echoes the token", async () => {
  const server = fakeServer({
    "POST /v1/connectors/check": json(
      { reason: "unreachable", message: "The server could not be reached. Try again shortly." },
      503,
      { "Retry-After": "30" },
    ),
  });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  render(
    <AddConnectorDialog
      open
      templates={[]}
      onOpenChange={vi.fn()}
      onAdded={vi.fn(async () => {})}
    />,
  );
  await openServerForm();
  const token = screen.getByLabelText("Token (optional)");
  expect(token).toHaveAttribute("type", "password");
  await userEvent.type(token, "example-token-value");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The server could not be reached. Try again shortly.",
  );
  expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
  expect(server.calls[0].body).toEqual({
    url: "https://mcp.example.com/mcp?token=x",
    key: "example-token-value",
  });
  expect(document.body.textContent).not.toContain("example-token-value");
});

it("closes the whole add when the server form is cancelled", async () => {
  const onOpenChange = vi.fn();
  render(
    <AddConnectorDialog
      open
      templates={[]}
      onOpenChange={onOpenChange}
      onAdded={vi.fn(async () => {})}
    />,
  );
  await userEvent.click(screen.getByRole("button", { name: "Add MCP server" }));
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(onOpenChange).toHaveBeenCalledWith(false);
});

it("explains a failed ready-made add with the server's message", async () => {
  const server = fakeServer({
    "POST /v1/connectors": json(
      { reason: "connector_exists", message: "That id is in use or was used before." },
      409,
    ),
  });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  render(
    <AddConnectorDialog
      open
      templates={[notesTemplate]}
      onOpenChange={vi.fn()}
      onAdded={vi.fn(async () => {})}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Add Notes" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "That id is in use or was used before.",
  );
});

it("says what to do when the server has no ready-made entries", () => {
  render(
    <AddConnectorDialog
      open
      templates={[]}
      onOpenChange={vi.fn()}
      onAdded={vi.fn(async () => {})}
    />,
  );
  expect(screen.getByText(/no ready-made connectors. Add an MCP server/)).toBeVisible();
});
