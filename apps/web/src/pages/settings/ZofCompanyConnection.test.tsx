import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { renderWithQueryClient } from "@/test/renderWithQueryClient";
import { ZofCompanyConnection } from "./ZofCompanyConnection";

const { fetchMock, openConsole } = vi.hoisted(() => ({ fetchMock: vi.fn(), openConsole: vi.fn() }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  authenticatedFetch: fetchMock,
}));
vi.mock("@/lib/zofTests", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  openZofConsole: openConsole,
}));
const admin = vi.hoisted(() => ({ value: true as boolean | null }));
vi.mock("@/hooks/useZofThirdEyeVariant", () => ({ useThirdEyeAdmin: () => admin.value }));

const CONNECT = "Connect this workspace to Zof";

function status(
  body: unknown,
  connect: { status: number; body: unknown } = { status: 200, body: {} },
) {
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) =>
    url === "/v1/zof/connect" && init?.method === "POST"
      ? new Response(JSON.stringify(connect.body), { status: connect.status })
      : new Response(JSON.stringify(body), { status: 200 }),
  );
}

const mount = () =>
  renderWithQueryClient(
    <MemoryRouter>
      <ZofCompanyConnection />
    </MemoryRouter>,
  );

beforeEach(() => {
  admin.value = true;
  fetchMock.mockReset();
  openConsole.mockReset();
});
afterEach(cleanup);

it("lets an admin connect a server that is set up for Zof but not connected yet", async () => {
  status(
    { connected: false, state: "not_connected", reason: "instance_not_connected" },
    { status: 200, body: { console_url: "https://console.example.test/approve", expires_in: 600 } },
  );
  mount();
  fireEvent.click(await screen.findByRole("button", { name: CONNECT }));
  await waitFor(() =>
    expect(openConsole).toHaveBeenCalledWith("https://console.example.test/approve"),
  );
});

it("says why a connect failed and keeps the button", async () => {
  status(
    { connected: false, state: "not_connected" },
    { status: 503, body: { code: "credential_store_not_configured" } },
  );
  mount();
  fireEvent.click(await screen.findByRole("button", { name: CONNECT }));
  expect(await screen.findByRole("alert")).toHaveTextContent("needs a credential store key");
  expect(screen.getByRole("button", { name: CONNECT })).toBeEnabled();
});

it.each(["revoked", "expired"])(
  "offers to connect again after the connection is %s",
  async (state) => {
    status({ connected: false, state });
    mount();
    expect(await screen.findByRole("button", { name: CONNECT })).toBeTruthy();
  },
);

it("explains to a member that an admin connects it", async () => {
  admin.value = false;
  status({ connected: false, state: "not_connected" });
  mount();
  expect(await screen.findByText(/Only an admin can connect it/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: CONNECT })).toBeNull();
});

it("names the company once connected", async () => {
  status({ connected: true, state: "connected", company_name: "Example Co" });
  mount();
  expect(await screen.findByText("Connected to Example Co.")).toBeTruthy();
  expect(screen.queryByRole("button", { name: CONNECT })).toBeNull();
});

it.each(["not_configured", "couldnt_check"])(
  "shows nothing when the state is %s",
  async (state) => {
    status({ connected: false, state });
    mount();
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText("Zof for this workspace")).toBeNull();
  },
);

it("asks nothing until the viewer's role is known", () => {
  admin.value = null;
  status({ connected: false, state: "not_connected" });
  mount();
  expect(fetchMock).not.toHaveBeenCalled();
  expect(screen.queryByText("Zof for this workspace")).toBeNull();
});

it("tells an admin to set the credential cipher first when the server has no credential store", async () => {
  status({ connected: false, state: "not_connected", reason: "credential_store_not_configured" });
  mount();
  expect(await screen.findByText(/ZOF_NEUTRAL_CREDENTIAL_CIPHER/)).toBeTruthy();
  expect(screen.getByRole("link", { name: "See the setup guide" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: CONNECT })).toBeNull();
});
