import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import * as identity from "@/lib/identity";
import { parseEvent } from "@/lib/sse";
import { handleSessionEvent, initChatStore, useChatStore } from "@/store/chatStore";
import { RoomLanes } from "./RoomLanes";

const ROOM = "conv_room";
const agent = (key: string, name: string, extra: Record<string, unknown> = {}) => ({
  key,
  name,
  harness: `${key}-native`,
  status: "idle",
  default: key === "claude",
  added_by_name: "Theo Vale",
  stoppable: true,
  waiting: 0,
  ...extra,
});
const busy = (activity: string | null) => ({
  status: "working",
  activity,
  started_at: Math.floor(Date.now() / 1000) - 130,
});
const room = (agents: unknown[], canStopAll = true) => ({
  people: [
    { id: "leila", name: "Leila Arden", role: "owner" },
    { id: "theo", name: "Theo Vale", role: "member" },
    { id: "sam", name: "Sam Reed", role: "member" },
    { id: "kim", name: "Kim Lund", role: "member" },
  ],
  agents,
  zof: false,
  addable: [],
  can_stop_all: canStopAll,
});

function show(body: unknown, { on = true, stop = () => Response.json({ stopped: [] }) } = {}) {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockImplementation(async (path) =>
      String(path).endsWith("/stop") ? stop() : Response.json(body),
    );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  initChatStore(client);
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ features: { room_collaboration: on } } as unknown as ServerInfo}
      >
        <RoomLanes sessionId={ROOM} />
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return fetch;
}

const lanes = () => screen.queryAllByTestId("room-lane").map((lane) => lane.textContent);

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChatStore.setState({ viewers: [] });
});

describe("RoomLanes", () => {
  it("shows what each working agent is doing, for how long, and what waits for it", async () => {
    show(
      room([
        agent("claude", "Claude Code", busy("editing web/pay.ts")),
        agent("codex", "Codex", { waiting: 2 }),
        agent("pi", "Pi"),
      ]),
    );
    await screen.findByText("1 agent working · 2 messages waiting");
    expect(lanes()).toEqual(["Claude editing web/pay.ts2mStop", "Codex idle2 messages waiting"]);
  });

  it("opens to everyone, with who is here", async () => {
    vi.spyOn(identity, "getCurrentAuthorId").mockReturnValue("leila");
    useChatStore.setState({
      viewers: [
        { userId: "leila", idle: false },
        { userId: "theo", idle: true },
        { userId: "kim", idle: false },
      ],
    });
    show(
      room([
        agent("claude", "Claude Code"),
        agent("codex", "Codex", { idle: true }),
        agent("pi", "Pi", { status: "offline" }),
      ]),
    );
    const toggle = await screen.findByRole("button", { name: "No agent is working" });
    expect(lanes()).toEqual([]);
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(lanes()).toEqual(["Claude idle", "Codex handed its work on", "Pi not started"]);
    const rows = within(screen.getByTestId("room-lanes")).getAllByRole("listitem");
    expect(rows.slice(0, 4).map((row) => row.textContent)).toEqual([
      "LALeila ArdenYou",
      "TVTheo ValeAway",
      "SRSam ReedNot here",
      "KLKim LundHere",
    ]);
  });

  it("follows the room's live activity until the turn ends", async () => {
    show(room([agent("claude", "Claude Code", busy(null)), agent("codex", "Codex")]));
    await waitFor(() => expect(lanes()).toEqual(["Claude working2mStop"]));
    const send = (type: string, data: Record<string, unknown>) =>
      act(() =>
        handleSessionEvent(
          parseEvent(type, { conversation_id: ROOM, agent_key: "claude", ...data })!,
          ROOM,
        ),
      );
    send("room.agent_activity", {
      activity: "running tests",
      started_at: Math.floor(Date.now() / 1000),
      waiting: 1,
    });
    await waitFor(() =>
      expect(lanes()).toEqual(["Claude running tests1 message waitingjust nowStop"]),
    );
    expect(parseEvent("room.agent_activity", { conversation_id: ROOM })).toBeNull();
  });

  it("shows an agent whose approval card the viewer sees as waiting for approval", async () => {
    const card = parseEvent("response.elicitation_request", {
      elicitation_id: "elicit_1",
      params: {
        message: "Codex wants to run a command",
        target_session_id: "conv_codex",
        room_agent: { key: "codex", name: "Codex" },
      },
    });
    expect(card).toMatchObject({ roomAgent: { key: "codex", name: "Codex" } });
    useChatStore.setState({
      conversationId: ROOM,
      blocks: [
        {
          type: "elicitation",
          elicitationId: "elicit_1",
          status: "pending",
          roomAgent: { key: "codex", name: "Codex" },
        } as never,
      ],
    });
    show(room([agent("claude", "Claude Code"), agent("codex", "Codex")]));
    await screen.findByText("1 agent waiting for approval");
    expect(lanes()).toEqual(["Codex waiting for approval"]);
    useChatStore.setState({ blocks: [] });
    await screen.findByText("No agent is working");
  });

  it("stops one agent, and says why when it can't", async () => {
    const fetch = show(
      room([agent("claude", "Claude Code", busy(null)), agent("codex", "Codex")]),
      {
        stop: () =>
          Response.json(
            { error: { code: "conflict", message: "Claude Code isn't working." } },
            { status: 409 },
          ),
      },
    );
    fireEvent.click(await screen.findByRole("button", { name: "Stop Claude Code" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Claude Code isn't working.");
    expect(fetch).toHaveBeenCalledWith(`/v1/sessions/${ROOM}/agents/claude/stop`, {
      method: "POST",
    });
  });

  it("offers Stop only where the viewer may, and Stop all to the owner", async () => {
    const working = [
      agent("claude", "Claude Code", { ...busy(null), stoppable: false }),
      agent("codex", "Codex", busy(null)),
      agent("pi", "Pi", busy(null)),
    ];
    show(room(working, false));
    await screen.findByText("3 agents working");
    expect(screen.queryByRole("button", { name: "Stop Claude Code" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Stop every agent" })).toBeNull();
    cleanup();

    show(room(working), { stop: () => Response.json({ stopped: ["codex"], failed: ["pi"] }) });
    fireEvent.click(await screen.findByRole("button", { name: "Stop every agent" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't stop Pi. Try again.");
  });

  it("says why Stop all couldn't stop an agent when the server knows", async () => {
    const working = [agent("codex", "Codex", busy(null)), agent("pi", "Pi", busy(null))];
    const why = "Pi is still starting, so it couldn't be stopped yet. Try again in a moment.";
    show(room(working), {
      stop: () => Response.json({ stopped: ["codex"], failed: ["pi"], reasons: { pi: why } }),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Stop every agent" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(why);
  });

  it("keeps the typing line where agents don't have their own copies", async () => {
    show(room([agent("claude", "Claude Code", busy(null)), agent("codex", "Codex")]), {
      on: false,
    });
    expect(await screen.findByTestId("room-typing")).toHaveTextContent("Claude Code is typing…");
    expect(screen.queryByTestId("room-lanes")).toBeNull();
  });
});
