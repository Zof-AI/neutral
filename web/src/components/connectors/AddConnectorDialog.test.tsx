import { fireEvent, render, screen } from "@testing-library/react";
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

it("adds by URL and closes once the probe passes", async () => {
  const server = fakeServer({ "POST /v1/connectors": json(tracker, 201) });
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
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Docs" } });
  fireEvent.change(screen.getByLabelText("Server URL"), {
    target: { value: " https://mcp.example.com/mcp?token=x " },
  });
  fireEvent.click(screen.getByRole("button", { name: "Check and add" }));
  await vi.waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  expect(onAdded).toHaveBeenCalled();
  expect(server.calls[0].body).toEqual({
    title: "Docs",
    url: "https://mcp.example.com/mcp?token=x",
  });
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
  expect(screen.getByText(/no ready-made connectors. Add one by URL/)).toBeVisible();
});
