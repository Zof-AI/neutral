import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as identity from "./identity";
import { roomActivityKey } from "./roomActivity";
import {
  fetchRoomChanges,
  invalidateRoomChanges,
  refreshRoomAfterActivity,
  roomChangesKey,
} from "./roomChanges";
import { applyRoomAgentActivity, roomMembersKey } from "./roomMembers";

const empty = { authors: [], files: [], unavailable: [], as_of: "2026-12-18T10:00:00Z" };

afterEach(() => vi.restoreAllMocks());

/** A client watching the room's changes, the way the open Changes tab does. */
function watching(room: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const observer = new QueryObserver(client, {
    queryKey: roomChangesKey(room),
    queryFn: ({ signal }) => fetchRoomChanges(room, signal),
  });
  const unsubscribe = observer.subscribe(() => {});
  return { client, observer, unsubscribe };
}

function slowServer() {
  const answers: ((response: Response) => void)[] = [];
  const aborted: string[] = [];
  const spy = vi.spyOn(identity, "authenticatedFetch").mockImplementation(
    (path, init) =>
      new Promise<Response>((resolve) => {
        init?.signal?.addEventListener("abort", () => aborted.push(String(path)));
        answers.push(resolve);
      }),
  );
  return { spy, answers, aborted };
}

describe("invalidateRoomChanges", () => {
  it("never aborts a read in flight, so a burst of events can't keep the tab loading", async () => {
    const server = slowServer();
    const { client, observer, unsubscribe } = watching("room-1");
    await vi.waitFor(() => expect(server.answers).toHaveLength(1));
    for (let i = 0; i < 5; i++) invalidateRoomChanges(client, "room-1");
    expect(server.aborted).toEqual([]);
    server.answers[0]!(Response.json(empty));
    await vi.waitFor(() => expect(observer.getCurrentResult().data).toBeDefined());
    // One more read for everything that happened while the first was out, not five.
    await vi.waitFor(() => expect(server.answers).toHaveLength(2));
    server.answers[1]!(Response.json(empty));
    await vi.waitFor(() => expect(observer.getCurrentResult().isFetching).toBe(false));
    expect(
      server.spy.mock.calls.filter(([path]) => String(path).endsWith("/changes")),
    ).toHaveLength(2);
    unsubscribe();
  });

  it("doesn't ask again for someone the server refused", async () => {
    const spy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(Response.json({ detail: "You need edit access." }, { status: 403 }));
    const { client, observer, unsubscribe } = watching("room-1");
    await vi.waitFor(() => expect(observer.getCurrentResult().isError).toBe(true));
    const reads = () => spy.mock.calls.filter(([path]) => String(path).endsWith("/changes")).length;
    const before = reads();
    invalidateRoomChanges(client, "room-1");
    invalidateRoomChanges(client, "room-1");
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(reads()).toBe(before);
    unsubscribe();
  });
});

describe("refreshRoomAfterActivity", () => {
  const members = (activity: string | null) => ({
    people: [],
    agents: [
      {
        key: "codex",
        name: "Codex",
        harness: "codex-native",
        status: "working",
        isDefault: false,
        addedByName: null,
        removable: false,
        canHandOff: true,
        handedOff: false,
        activity,
        startedAt: null,
        waiting: 0,
      },
    ],
    zof: false,
    addable: [],
  });

  it("reads the changes again once an agent moves on from editing a file", () => {
    const client = new QueryClient();
    client.setQueryData(roomMembersKey("room-1"), members("editing a file"));
    client.setQueryData(roomChangesKey("room-1"), empty);
    client.setQueryData(roomActivityKey("room-1"), { pages: [], pageParams: [] });
    const invalidate = vi.spyOn(client, "invalidateQueries");
    refreshRoomAfterActivity(client, "room-1", "codex", () =>
      applyRoomAgentActivity(client, "room-1", "codex", {
        activity: "running a command",
        startedAt: null,
        waiting: 0,
      }),
    );
    const keys = invalidate.mock.calls.map(([filters]) => filters?.queryKey);
    expect(keys).toContainEqual(roomChangesKey("room-1"));
    expect(keys).toContainEqual(roomActivityKey("room-1"));
  });

  it("leaves the changes alone while the agent only reads or thinks", () => {
    const client = new QueryClient();
    client.setQueryData(roomMembersKey("room-1"), members("reading a file"));
    client.setQueryData(roomChangesKey("room-1"), empty);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    refreshRoomAfterActivity(client, "room-1", "codex", () =>
      applyRoomAgentActivity(client, "room-1", "codex", {
        activity: "thinking",
        startedAt: null,
        waiting: 0,
      }),
    );
    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).not.toContainEqual(
      roomChangesKey("room-1"),
    );
  });
});
