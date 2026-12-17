import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type { ConversationItem } from "@/lib/conversationItems";
import * as identity from "@/lib/identity";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import { type RoomMembers, roomMembersKey } from "@/lib/roomMembers";
import { roomRequestItem } from "@/lib/roomRequestItems";
import { parseEvent } from "@/lib/sse";
import { handleSessionEvent } from "@/store/chatStore";
import {
  clearRoomRequestDecisions,
  recordRoomRequestDecisionsFromItems,
} from "@/store/roomRequestStore";
import { RoomRequestCard } from "./RoomRequestCard";

const ROOM = "conv_room";
const NOW = Date.parse("2026-12-15T10:00:00Z");
const ASKED = "@Codex, delete   the **old** retries.\nThen push.";

const item = (resource: Record<string, unknown> = {}) => ({
  id: "req1",
  type: "resource_event",
  response_id: "zof_speaker_1",
  status: "completed",
  event_type: "neutral.room.request",
  resource_type: "room_request",
  resource_id: "req1",
  resource: {
    id: "req1",
    agent: "codex",
    agent_name: "Codex",
    adder: "leila@example.test",
    adder_name: "Leila",
    from: "theo@example.test",
    from_name: "Theo",
    text: ASKED,
    files: [],
    file_names: [],
    request_digest: "d1",
    expires_at: "2026-12-16T10:00:00Z",
    ...resource,
  },
});

const decided = (status: string, reason: string | null = null) => ({
  id: "dec1",
  type: "resource_event",
  response_id: "zof_speaker_1",
  event_type: "neutral.room.request_decided",
  resource_type: "room_request_decision",
  resource_id: "req1",
  resource: { id: "req1", status, reason },
});

const info = (on: boolean) => ({ features: { room_collaboration: on } }) as unknown as ServerInfo;

function show(
  viewer: string | null,
  resource: Record<string, unknown> = {},
  roomsOn = true,
  expiredBefore: number | null = null,
) {
  vi.spyOn(identity, "getCurrentUserId").mockReturnValue(viewer);
  const queries = new QueryClient();
  const members: RoomMembers = {
    people: [],
    agents: [],
    zof: false,
    addable: [],
    requestsExpiredBefore: expiredBefore,
  };
  queries.setQueryData(roomMembersKey(ROOM), members);
  return render(
    <QueryClientProvider client={queries}>
      <CapabilitiesProvider info={info(roomsOn)}>
        <ConversationScopeContext.Provider value={ROOM}>
          <RoomRequestCard request={roomRequestItem(item(resource))!} />
        </ConversationScopeContext.Provider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW });
});

afterEach(() => {
  cleanup();
  clearRoomRequestDecisions();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("RoomRequestCard", () => {
  it("shows the adder the exact text with Approve and Decline", () => {
    show("leila@example.test", { file_names: ["log.txt"] });
    expect(screen.getByText("Theo asked Codex")).toBeInTheDocument();
    expect(screen.getByText((_, node) => node?.textContent === ASKED)).toBeInTheDocument();
    expect(screen.getByText("log.txt")).toBeInTheDocument();
    expect(screen.getByText("Runs on your computer and account.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Decline" })).toBeEnabled();
  });

  it.each(["theo@example.test", "owner@example.test", null])(
    "shows %s only who it waits for",
    (viewer) => {
      show(viewer);
      expect(screen.queryByRole("button")).toBeNull();
      expect(screen.getByText("Waiting for Leila to approve")).toBeInTheDocument();
    },
  );

  it("sends only the decision, then shows it", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(Response.json({ id: "req1", status: "approved" }));
    show("leila@example.test");
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    expect(fetch.mock.calls[0]?.[0]).toBe(`/v1/sessions/${ROOM}/requests/req1`);
    expect(fetch.mock.calls[0]?.[1]?.body).toBe(
      JSON.stringify({ decision: "approve", request_digest: "d1" }),
    );
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Approved by Leila"));
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows everyone the decision when the room hears it", () => {
    show("theo@example.test");
    const event = parseEvent("response.output_item.done", { item: decided("approved") });
    act(() => handleSessionEvent(event!, ROOM));
    expect(screen.getByRole("status")).toHaveTextContent("Approved by Leila");
  });

  it("says why a decision failed and lets you try again", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
      Response.json({ error: { code: "conflict", message: "Codex is offline." } }, { status: 409 }),
    );
    show("leila@example.test");
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Codex is offline.");
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
  });

  it.each([
    ["declined", null, "Declined by Leila"],
    ["expired", null, "Expired after 24 hours"],
    ["expired", "Rooms were turned off.", "Rooms were turned off."],
    ["void", "Codex was removed from this room.", "Codex was removed from this room."],
  ])("shows a request that ended as %s from the room's history", (status, reason, said) => {
    recordRoomRequestDecisionsFromItems([null, decided(status, reason)]);
    show("leila@example.test");
    expect(screen.getByRole("status")).toHaveTextContent(said);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("can't be answered while rooms are turned off, and says why", () => {
    show("leila@example.test", {}, false);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Rooms are turned off on this server");
  });

  it("expires while it is on screen", () => {
    show("leila@example.test");
    act(() => vi.advanceTimersByTime(24 * 60 * 60 * 1000 + 1));
    expect(screen.getByRole("status")).toHaveTextContent("Expired after 24 hours");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("drops a request it can't show in full, so nobody approves it blind", () => {
    expect(roomRequestItem(item({ text: null }))).toBeNull();
    expect(roomRequestItem(item({ file_names: "x" }))).toBeNull();
    expect(roomRequestItem(item({ request_digest: null }))).toBeNull();
    // A card that names another request would approve that one.
    expect(roomRequestItem(item({ id: "req2" }))).toBeNull();
    expect(roomRequestItem(item({ expires_at: "soon" }))).toBeNull();
  });

  it("stands on its own in the chat, live and after a reload", () => {
    const blocks = itemsToBlocks([item()] as unknown as ConversationItem[]);
    expect(buildBubbles(blocks, null).map((bubble) => bubble.kind)).toEqual(["room_request"]);
    expect(parseEvent("response.output_item.done", { item: item() })?.type).toBe("room_request");
  });
});

describe("a request asked before an admin's rooms switch", () => {
  const WERE_OFF = /Rooms were turned off on this server, so this request expired/;

  it("shows it expired, with no choice to make", () => {
    show("leila@example.test", { created_at: "2026-12-15T09:00:00Z" }, true, NOW - 1000);
    expect(screen.getByRole("status").textContent).toMatch(WERE_OFF);
    expect(screen.queryByRole("button", { name: /Approve/ })).toBeNull();
  });

  it("stays open when it was asked after rooms came back on", () => {
    show("leila@example.test", { created_at: "2026-12-15T09:59:59Z" }, true, NOW - 60_000);
    expect(screen.getByRole("button", { name: /Approve/ })).toBeTruthy();
  });

  it("counts a card without a time as asked before", () => {
    show("leila@example.test", {}, true, NOW - 60_000);
    expect(screen.getByRole("status").textContent).toMatch(WERE_OFF);
    expect(screen.queryByRole("button", { name: /Approve/ })).toBeNull();
  });
});
