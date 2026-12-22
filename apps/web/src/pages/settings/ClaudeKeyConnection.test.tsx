import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ClaudeKeyConnection } from "./ClaudeKeyConnection";

const { fetchMock } = vi.hoisted(() => ({ fetchMock: vi.fn() }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  authenticatedFetch: fetchMock,
}));

const KEY = "sk-ant-api03-fake-key-for-the-test-000111222";
const state = { connected: false, enabled: true, refuse: null as string | null };

beforeEach(() => {
  state.connected = false;
  state.enabled = true;
  state.refuse = null;
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "PUT") {
      if (state.refuse)
        return new Response(JSON.stringify({ detail: state.refuse }), { status: 400 });
      state.connected = true;
      return new Response(JSON.stringify({ connected: true }), { status: 200 });
    }
    if (init?.method === "DELETE") {
      state.connected = false;
      return new Response(JSON.stringify({ disconnected: true }), { status: 200 });
    }
    expect(url).toBe("/v1/connections/claude/status");
    return new Response(
      JSON.stringify({ enabled: state.enabled, connected: state.connected, connected_at: null }),
      { status: 200 },
    );
  });
});
afterEach(cleanup);

const mount = () =>
  render(
    <MemoryRouter>
      <ClaudeKeyConnection />
    </MemoryRouter>,
  );

it("saves a pasted key once and never shows it again", async () => {
  mount();
  fireEvent.change(await screen.findByTestId("claude-key-input"), { target: { value: KEY } });
  fireEvent.click(screen.getByRole("button", { name: "Save key" }));
  await screen.findByRole("button", { name: "Remove key" });
  const put = fetchMock.mock.calls.find(([, init]) => init?.method === "PUT");
  expect(JSON.parse(String(put?.[1]?.body))).toEqual({ api_key: KEY });
  expect(document.body.textContent).not.toContain(KEY);
  expect(screen.getByText(/never enters a sandbox/)).toBeTruthy();
});

it("says why the server refused a key and keeps the form", async () => {
  state.refuse = "That's a Claude subscription token.";
  mount();
  fireEvent.change(await screen.findByTestId("claude-key-input"), { target: { value: KEY } });
  fireEvent.click(screen.getByRole("button", { name: "Save key" }));
  expect((await screen.findByRole("alert")).textContent).toBe(state.refuse);
  expect(screen.getByTestId("claude-key-input")).toBeTruthy();
});

it("removes a saved key", async () => {
  state.connected = true;
  mount();
  fireEvent.click(await screen.findByRole("button", { name: "Remove key" }));
  await screen.findByTestId("claude-key-input");
  expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(true);
});

it("shows nothing when an admin turned the feature off", async () => {
  state.enabled = false;
  const { container } = mount();
  await waitFor(() => expect(fetchMock).toHaveBeenCalled());
  await waitFor(() => expect(container.textContent).toBe(""));
});
