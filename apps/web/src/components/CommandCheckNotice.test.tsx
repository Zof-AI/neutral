import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useChatStore } from "@/store/chatStore";
import { SessionCommandCheckNotice, useSessionCommandCheckNotice } from "./CommandCheckNotice";

function Chat({ lastMessageId }: { lastMessageId?: string }) {
  const { notice, isNew } = useSessionCommandCheckNotice("conv_1", lastMessageId);
  return (
    <>
      {!isNew && <SessionCommandCheckNotice notice={notice} />}
      <p>messages</p>
      {isNew && <SessionCommandCheckNotice notice={notice} />}
    </>
  );
}

function renderNotice(answer: unknown, lastMessageId?: string) {
  const fetch = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => answer });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient();
  const chat = (id?: string) => (
    <QueryClientProvider client={client}>
      <Chat lastMessageId={id} />
    </QueryClientProvider>
  );
  const { rerender } = render(chat(lastMessageId));
  return Object.assign(fetch, { client, send: (id: string) => rerender(chat(id)) });
}

function body(session_notice: string | null) {
  return { data: [], command_check: { policy_notice: "p", session_notice } };
}

/** Whether the notice comes after the messages. */
function isBelow(note: HTMLElement) {
  const order = screen.getByText("messages").compareDocumentPosition(note);
  return (order & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
}

afterEach(() => {
  cleanup();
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

  it("is at the start when the session already had it", async () => {
    renderNotice(body("Not all."), "msg_1");
    expect(isBelow(await screen.findByRole("note"))).toBe(false);
  });

  it("shows below the messages when a policy is added there, until the next message", async () => {
    const fetch = renderNotice(body(null), "msg_1");
    await waitFor(() =>
      expect(fetch.client.getQueryData(["policies", "conv_1"])).toEqual(body(null)),
    );
    await act(async () => {});
    fetch.mockResolvedValue({ ok: true, status: 200, json: async () => body("Not all.") });
    await act(() => fetch.client.invalidateQueries({ queryKey: ["policies", "conv_1"] }));
    expect(isBelow(await screen.findByRole("note"))).toBe(true);
    fetch.send("msg_2");
    expect(isBelow(screen.getByRole("note"))).toBe(false);
    expect(screen.getAllByRole("note")).toHaveLength(1);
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
