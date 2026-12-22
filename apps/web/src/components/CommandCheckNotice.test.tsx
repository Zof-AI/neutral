import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useChatStore } from "@/store/chatStore";
import { SessionCommandCheckNotice } from "./CommandCheckNotice";

function renderNotice(body: unknown) {
  const fetch = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => body });
  vi.stubGlobal("fetch", fetch);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SessionCommandCheckNotice sessionId="conv_1" />
    </QueryClientProvider>,
  );
  return fetch;
}

afterEach(() => {
  vi.unstubAllGlobals();
  useChatStore.setState({ sessionStatus: "idle" });
});

describe("SessionCommandCheckNotice", () => {
  it("shows the server's line with a link to the full list", async () => {
    renderNotice({ data: [], command_check: { policy_notice: "p", session_notice: "Not all." } });
    expect(await screen.findByRole("note")).toHaveTextContent("Not all.");
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      expect.stringContaining("POLICIES.md#which-agents-are-checked-before-a-command-runs"),
    );
  });

  it("asks again once the agent starts, which can turn its check off", async () => {
    const fetch = renderNotice({ data: [], command_check: null });
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    fetch.mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        data: [],
        command_check: { policy_notice: "p", session_notice: "Off." },
      }),
    });
    act(() => useChatStore.setState({ sessionStatus: "running" }));
    expect(await screen.findByRole("note")).toHaveTextContent("Off.");
  });

  it.each([
    ["no policy on commands is in force", { policy_notice: "p", session_notice: null }],
    ["every command is checked", null],
    ["the server is older", undefined],
  ])("shows nothing when %s", async (_case, command_check) => {
    const fetch = renderNotice({ data: [], command_check });
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    await fetch.mock.results[0].value;
    expect(screen.queryByRole("note")).toBeNull();
  });
});
