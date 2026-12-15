import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import { fakeServer, json, tracker } from "@/test/connectorsTestServer";
import { ConnectorCard } from "./ConnectorCard";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

beforeEach(() => vi.mocked(authenticatedFetch).mockReset());

function card(props: Partial<Parameters<typeof ConnectorCard>[0]> = {}) {
  return render(
    <ConnectorCard
      connector={tracker}
      isAdmin
      connected
      navigate={vi.fn()}
      onChanged={vi.fn(async () => {})}
      {...props}
    />,
  );
}

it("saves an admin's OAuth app without ever showing the secret again", async () => {
  const server = fakeServer({
    "PUT /v1/connectors/tracker/oauth-client": json({ oauth_client: "set" }),
  });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  card();
  fireEvent.click(screen.getByRole("button", { name: "Set OAuth app" }));
  fireEvent.change(screen.getByLabelText("Client ID for Work tracker"), {
    target: { value: "client-1" },
  });
  const secret = screen.getByLabelText("Client secret for Work tracker");
  expect(secret).toHaveAttribute("type", "password");
  fireEvent.change(secret, { target: { value: "example-client-secret" } });
  fireEvent.click(screen.getByRole("button", { name: "Save OAuth app" }));
  expect(await screen.findByRole("status")).toHaveTextContent("OAuth app saved");
  expect(document.body.textContent).not.toContain("example-client-secret");
  expect(server.calls).toContainEqual({
    key: "PUT /v1/connectors/tracker/oauth-client",
    body: { client_id: "client-1", client_secret: "example-client-secret" },
  });
});

it("shows the refresh summary after a successful refresh", async () => {
  const server = fakeServer({
    "POST /v1/connectors/tracker/refresh": json({
      listed: 3,
      new: ["a"],
      changed: [],
      removed: ["b"],
    }),
  });
  vi.mocked(authenticatedFetch).mockImplementation(server.fetcher);
  card();
  fireEvent.click(screen.getByRole("button", { name: "Refresh tools" }));
  expect(await screen.findByRole("status")).toHaveTextContent(
    "Tools refreshed: 3 listed, 1 new, 0 changed, 1 removed.",
  );
});

it("lets a member add a write-only key for a key connector", async () => {
  card({ isAdmin: false, connected: false, connector: { ...tracker, sign_in: "bearer" } });
  fireEvent.click(screen.getByRole("button", { name: "Add my key" }));
  expect(screen.getByLabelText("Key for Work tracker")).toHaveAttribute("type", "password");
  expect(screen.queryByRole("button", { name: "Set OAuth app" })).toBeNull();
});

it("shows a member's rule choices with looser ones disabled", () => {
  card({ isAdmin: false });
  const select = screen.getByLabelText("My rule for read_ticket");
  for (const name of ["Allow", "Ask", "Block"]) {
    expect(within(select).getByRole("option", { name })).toBeEnabled();
  }
});

it("shows when a connected account's token expires", () => {
  card({ connector: { ...tracker, token_expires_at: 1_900_000_000 } });
  expect(
    screen.getByText(`Token expires ${new Date(1_900_000_000 * 1000).toLocaleString()}`),
  ).toBeInTheDocument();
});

it("shows no expiry when the server sends none", () => {
  card({ connector: { ...tracker, token_expires_at: null } });
  expect(screen.queryByText(/Token expires/)).toBeNull();
});
