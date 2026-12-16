import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as identity from "@/lib/identity";
import { useChatStore } from "@/store/chatStore";
import { RoomAgentSessionLink } from "./RoomAgentSessionLink";

function show(sessionId: string | null) {
  const fetch = vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
    Response.json({
      people: [],
      agents: [{ key: "codex", name: "Codex", harness: "codex-native", session_id: sessionId }],
    }),
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <RoomAgentSessionLink agent={{ key: "codex", name: "Codex", failed: true }} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetch;
}

beforeEach(() => useChatStore.setState({ conversationId: "room" }));
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChatStore.setState({ conversationId: null });
});

it("links the person who can open it to the failed agent's session", async () => {
  show("agent-session");
  expect(await screen.findByRole("link", { name: "Open Codex's session" })).toHaveAttribute(
    "href",
    "/c/agent-session",
  );
});

it("offers no link to someone the server won't let in", async () => {
  const fetch = show(null);
  await waitFor(() => expect(fetch).toHaveBeenCalled());
  expect(screen.queryByRole("link")).toBeNull();
});
