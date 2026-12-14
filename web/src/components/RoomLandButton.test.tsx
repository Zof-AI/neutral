import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import * as identity from "@/lib/identity";
import { parseEvent } from "@/lib/sse";
import { handleSessionEvent } from "@/store/chatStore";
import { clearRoomLandEnds, recordRoomLandEndsFromItems } from "@/store/roomLandStore";
import * as thirdEye from "@/store/zofThirdEyeStore";
import { RoomLandButton } from "./RoomLandButton";

const ROOM = "conv_room";
const LAND_PATH = `/v1/sessions/${ROOM}/land`;

const agent = (key: string, isDefault: boolean) => ({
  key,
  name: key,
  harness: "codex-native",
  status: "idle",
  default: isDefault,
  removable: !isDefault,
});

const baseMembers = {
  people: [{ id: "u1", name: "Leila Arden", role: "owner" }],
  agents: [agent("claude-code", true), agent("frontend", false)],
  zof: true,
  addable: [],
  can_manage: true,
};

const info = (on: boolean) => ({ features: { room_collaboration: on } }) as unknown as ServerInfo;

const LAND_ID = "land-1";
const STARTED = "2026-12-14T10:00:00Z";
const accepted =
  (landId = LAND_ID, startedAt = STARTED) =>
  () =>
    Response.json({ landing: true, land_id: landId, started_at: startedAt }, { status: 202 });

const endFields = (overrides: Record<string, unknown> = {}) => ({
  conversation_id: ROOM,
  land_id: LAND_ID,
  outcome: "landed",
  sentence: "Leila Arden landed frontend's work after Zof's check.",
  commit: "abc123",
  started_at: STARTED,
  ...overrides,
});

/** The typed stream event the server publishes when a Land run ends. */
function landEnded(overrides: Record<string, unknown> = {}) {
  const event = parseEvent("room.land_ended", endFields(overrides));
  expect(event).not.toBeNull();
  act(() => handleSessionEvent(event!, ROOM));
}

/** The same end, as the stored room item a reconnect's gap fill delivers. */
function landEndedItem(overrides: Record<string, unknown> = {}) {
  const { conversation_id: _room, ...resource } = endFields(overrides);
  const event = parseEvent("response.output_item.done", {
    item: {
      id: `item-${String(resource.land_id)}`,
      type: "resource_event",
      response_id: "zof_speaker_0",
      event_type: "neutral.room.land_ended",
      resource_type: "room_land_ended",
      resource_id: ROOM,
      resource,
    },
  });
  expect(event).not.toBeNull();
  act(() => handleSessionEvent(event!, ROOM));
}

function mockServer(
  members: Record<string, unknown> = baseMembers,
  land: () => Response | Promise<Response> = accepted(),
) {
  return vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) => {
    if (typeof path === "string" && /^\/v1\/sessions\/[^/]+\/members$/.test(path))
      return Response.json(members);
    if (path === LAND_PATH) return land();
    return new Response(null, { status: 404 });
  });
}

function renderButton(flag = true, sessionId = ROOM) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (room: string) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={info(flag)}>
        <RoomLandButton sessionId={room} />
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(tree(sessionId));
  return { ...view, switchTo: (room: string) => view.rerender(tree(room)) };
}

const status = () => screen.getByTestId("room-land-status");

const landCalls = (fetch: ReturnType<typeof mockServer>) =>
  fetch.mock.calls.filter(([path]) => path === LAND_PATH);

afterEach(() => {
  cleanup();
  clearRoomLandEnds();
  vi.restoreAllMocks();
});

describe("RoomLandButton", () => {
  it("shows Land to an owner or manager when the room has member agents", async () => {
    mockServer();
    renderButton();
    expect(await screen.findByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("is hidden from people who can't manage the room", async () => {
    const fetch = mockServer({ ...baseMembers, can_manage: false });
    const { container } = renderButton();
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    await act(async () => {});
    expect(container).toBeEmptyDOMElement();
  });

  it("is hidden when the room has only its own agent", async () => {
    const fetch = mockServer({ ...baseMembers, agents: [agent("claude-code", true)] });
    const { container } = renderButton();
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    await act(async () => {});
    expect(container).toBeEmptyDOMElement();
  });

  it("is hidden when room collaboration is off", async () => {
    mockServer();
    const { container } = renderButton(false);
    await act(async () => {});
    expect(container).toBeEmptyDOMElement();
  });

  it("runs, then shows the landing when its run ends", async () => {
    const fetch = mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() => expect(landCalls(fetch)).toHaveLength(1));
    expect(landCalls(fetch)[0]?.[1]).toMatchObject({ method: "POST" });
    expect(await screen.findByText("Zof is checking the combined work…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Land" })).toBeDisabled();
    landEnded();
    await waitFor(() =>
      expect(status()).toHaveTextContent("Leila Arden landed frontend's work after Zof's check."),
    );
    expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("shows Zof's sentence when the run is refused", async () => {
    mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    const sentence = "Land didn't run because the combined change failed Zof's check.";
    landEnded({ outcome: "refused", sentence, commit: null });
    await waitFor(() => expect(status()).toHaveTextContent(sentence));
    expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("ignores the end of another Land run", async () => {
    mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    landEnded({ land_id: "land-other" });
    landEndedItem({ land_id: "land-other" });
    expect(screen.getByText("Zof is checking the combined work…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Land" })).toBeDisabled();
  });

  it("ignores an older end loaded from history", async () => {
    mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    // A gap fill after a reconnect delivers an earlier run's end.
    landEndedItem({ land_id: "land-0", started_at: "2026-12-14T09:00:00Z" });
    // Even with this run's id, an end from before the press doesn't count.
    landEnded({ started_at: "2026-12-14T09:59:59Z" });
    expect(screen.getByText("Zof is checking the combined work…")).toBeInTheDocument();
    landEndedItem();
    await waitFor(() => expect(status()).toHaveTextContent("landed frontend's work"));
  });

  it("follows a joined press to the shared run's end", async () => {
    const fetch = mockServer(baseMembers, accepted("land-shared", "2026-12-14T09:58:00Z"));
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    expect(landCalls(fetch)).toHaveLength(1);
    landEnded({ land_id: "land-shared", started_at: "2026-12-14T09:58:00Z" });
    await waitFor(() => expect(status()).toHaveTextContent("landed frontend's work"));
  });

  it("lets you press again after 25 minutes with no end", async () => {
    // Fake timers from the start, so the wait is scheduled on them; time still flows for findBy.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      mockServer();
      renderButton();
      fireEvent.click(await screen.findByRole("button", { name: "Land" }));
      await screen.findByText("Zof is checking the combined work…");
      act(() => vi.advanceTimersByTime(24 * 60 * 1000));
      expect(screen.getByRole("button", { name: "Land" })).toBeDisabled();
      act(() => vi.advanceTimersByTime(60 * 1000));
      expect(status()).toHaveTextContent("Still checking? Reload to see the result.");
      expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("resolves on an end recorded from fetched room items", async () => {
    mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    act(() =>
      recordRoomLandEndsFromItems(ROOM, [
        {
          type: "resource_event",
          event_type: "neutral.room.land_ended",
          resource_type: "room_land_ended",
          resource: endFields(),
        },
      ]),
    );
    await waitFor(() => expect(status()).toHaveTextContent("landed frontend's work"));
  });

  it("still resolves on a real end after the timeout, in muted text", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      mockServer();
      renderButton();
      fireEvent.click(await screen.findByRole("button", { name: "Land" }));
      await screen.findByText("Zof is checking the combined work…");
      act(() => vi.advanceTimersByTime(25 * 60 * 1000));
      expect(status()).toHaveTextContent("Still checking? Reload to see the result.");
      expect(status()).not.toHaveClass("text-destructive");
    } finally {
      vi.useRealTimers();
    }
    landEnded();
    await waitFor(() => expect(status()).toHaveTextContent("landed frontend's work"));
  });

  it("says it can't follow a Land the server didn't name", async () => {
    mockServer(baseMembers, () => Response.json({ landing: true }, { status: 202 }));
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() =>
      expect(status()).toHaveTextContent("Land started, but this page can't follow it."),
    );
    expect(status()).not.toHaveClass("text-destructive");
    expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("shows the server's sentence on a 409", async () => {
    const sentence = "Land needs Zof's check. Invite Zof to this room first.";
    mockServer(baseMembers, () =>
      Response.json({ error: { code: "conflict", message: sentence } }, { status: 409 }),
    );
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() => expect(status()).toHaveTextContent(sentence));
    expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("shows the server's sentence on a 503, and lets you retry", async () => {
    let calls = 0;
    const fetch = mockServer(baseMembers, () => {
      calls += 1;
      return calls === 1
        ? new Response(JSON.stringify({ error: { message: "busy" } }), {
            status: 503,
            headers: { "Retry-After": "5" },
          })
        : accepted()();
    });
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() => expect(status()).toHaveTextContent("busy"));
    fireEvent.click(screen.getByRole("button", { name: "Land" }));
    expect(await screen.findByText("Zof is checking the combined work…")).toBeInTheDocument();
    expect(landCalls(fetch)).toHaveLength(2);
  });

  it("opens the Zof invite instead of landing when Zof isn't in the room", async () => {
    const fetch = mockServer({ ...baseMembers, zof: false });
    const invite = vi.spyOn(thirdEye, "showThirdEyeMenuInvite").mockImplementation(() => {});
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() => expect(invite).toHaveBeenCalled());
    expect(invite.mock.calls[0]?.[0]).toBe(ROOM);
    expect(landCalls(fetch)).toHaveLength(0);
  });

  it("keeps a live region present, busy while Zof checks", async () => {
    mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    expect(status()).toHaveAttribute("aria-live", "polite");
    expect(status()).toHaveAttribute("aria-busy", "true");
    landEnded();
    await waitFor(() => expect(status()).toHaveAttribute("aria-busy", "false"));
  });

  it("starts fresh in another room", async () => {
    mockServer();
    const view = renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    view.switchTo("conv_other");
    const button = await screen.findByRole("button", { name: "Land" });
    await waitFor(() => expect(button).toBeEnabled());
    expect(status()).toBeEmptyDOMElement();
  });

  it("says the server couldn't be reached on a network error", async () => {
    mockServer(baseMembers, () => {
      throw new TypeError("Failed to fetch");
    });
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() =>
      expect(status()).toHaveTextContent("Couldn't reach the server. Try again."),
    );
    expect(status()).not.toHaveTextContent("Failed to fetch");
  });

  it("wraps a long failure sentence instead of cutting it off", async () => {
    const sentence =
      "Land didn't run because newer work replaced the checked change. Press Land again.";
    mockServer(baseMembers, () =>
      Response.json({ error: { code: "conflict", message: sentence } }, { status: 409 }),
    );
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() => expect(status()).toHaveTextContent(sentence));
    expect(status().innerHTML).not.toContain("truncate");
  });
});
