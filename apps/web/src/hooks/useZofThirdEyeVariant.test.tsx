import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type { ComposerSend } from "@/lib/zofThirdEye";
import { useChatStore } from "@/store/chatStore";
import { collapseThirdEyeInvite, useZofThirdEyeStore } from "@/store/zofThirdEyeStore";
import {
  useZofMentionInvite,
  useZofThirdEyeSend,
  useZofThirdEyeSituation,
} from "./useZofThirdEyeVariant";

const mocks = vi.hoisted(() => ({
  info: "loading" as unknown,
  bootFallback: false,
  zofListed: null as boolean | null,
  status: vi.fn(),
  members: vi.fn(),
}));

vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => mocks.info }));
vi.mock("@/lib/bootCapabilities", () => ({ isBootFallbackInfo: () => mocks.bootFallback }));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useZofHarnessListed: () => mocks.zofListed,
}));
vi.mock("@/lib/zofWorkspaceConnection", () => ({ zofWorkspaceStatus: mocks.status }));
vi.mock("@/lib/roomMembers", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  fetchRoomMembers: mocks.members,
}));

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const situation = (sessionId: string | null = "conv_room") =>
  renderHook(() => useZofThirdEyeSituation(sessionId), { wrapper }).result;

beforeEach(() => {
  mocks.info = { enabled_connections: [] };
  mocks.bootFallback = false;
  mocks.zofListed = false;
  mocks.status.mockReset();
  // A server without shared rooms answers 404, which fetchRoomMembers reports as null.
  mocks.members.mockReset().mockResolvedValue(null);
});

afterEach(() => useZofThirdEyeStore.setState({ invites: {} }));

describe("useZofThirdEyeSituation", () => {
  it("never intercepts while server info or the harness list is unknown", () => {
    mocks.info = "loading";
    expect(situation().current).toBeNull();
    mocks.info = { enabled_connections: [] };
    mocks.bootFallback = true;
    expect(situation().current).toBeNull();
    mocks.bootFallback = false;
    mocks.zofListed = null;
    expect(situation().current).toBeNull();
  });

  it("treats a failed /v1/info probe as unknown, not as a server without Zof", () => {
    mocks.info = FALLBACK_SERVER_INFO;
    expect(situation().current).toBeNull();
  });

  it("shows the server card without asking for the viewer's status", async () => {
    const result = situation();
    await waitFor(() => expect(result.current).toBe("server"));
    expect(mocks.status).not.toHaveBeenCalled();
  });

  it("never intercepts where the room says Zof answers (rooms routing, verification)", async () => {
    mocks.members.mockResolvedValue({ people: [], agents: [], zof: true, addable: [] });
    const result = situation();
    await waitFor(() => expect(mocks.members).toHaveBeenCalled());
    await act(async () => {});
    expect(result.current).toBeNull();
  });

  it("keeps the card in a room whose server has no Zof at all", async () => {
    mocks.members.mockResolvedValue({ people: [], agents: [], zof: false, addable: [] });
    const result = situation();
    await waitFor(() => expect(result.current).toBe("server"));
  });

  it("does not intercept while the room's members are loading or unreadable", async () => {
    mocks.members.mockRejectedValue(new Error("503"));
    const result = situation();
    expect(result.current).toBeNull();
    await waitFor(() => expect(mocks.members).toHaveBeenCalled());
    await act(async () => {});
    expect(result.current).toBeNull();
  });

  it("asks the viewer's status and asks for a connection when disconnected", async () => {
    mocks.info = { enabled_connections: ["zof"] };
    mocks.status.mockResolvedValue({ kind: "disconnected" });
    const result = situation();
    await waitFor(() => expect(result.current).toBe("connection"));
  });

  it("does not intercept when the status can't be read", async () => {
    mocks.info = { enabled_connections: ["zof"] };
    mocks.status.mockRejectedValue(new Error("503"));
    const result = situation();
    await waitFor(() => expect(mocks.status).toHaveBeenCalled());
    expect(result.current).toBeNull();
  });
});

describe("useZofThirdEyeSend", () => {
  const room = "conv_room";

  function sendHook(forward: ComposerSend, sessionId: string | null = room) {
    return renderHook(() => useZofThirdEyeSend(forward, sessionId), { wrapper }).result;
  }

  it("keeps an intercepted @Zof message from the agent and records it", async () => {
    useChatStore.setState({ conversationId: room, blocks: [] });
    const forward = vi.fn<ComposerSend>();
    const send = sendHook(forward);
    await waitFor(() => expect(mocks.members).toHaveBeenCalled());
    await act(async () => {});

    act(() => send.current("@Zof test this change"));

    expect(forward).not.toHaveBeenCalled();
    expect(useZofThirdEyeStore.getState().invites[room]).toEqual([
      expect.objectContaining({ text: "@Zof test this change", situation: "server" }),
    ]);
  });

  it("sends as usual when availability is unknown", () => {
    mocks.info = FALLBACK_SERVER_INFO;
    const forward = vi.fn<ComposerSend>();
    const send = sendHook(forward);

    act(() => send.current("@Zof is this safe?"));

    expect(forward).toHaveBeenCalledWith("@Zof is this safe?", undefined, undefined, undefined);
    expect(useZofThirdEyeStore.getState().invites[room]).toBeUndefined();
  });

  it("never intercepts in a session that hasn't been created yet", () => {
    const forward = vi.fn<ComposerSend>();
    const send = sendHook(forward, null);
    act(() => send.current("@Zof hi"));
    expect(forward).toHaveBeenCalled();
  });
});

describe("useZofMentionInvite", () => {
  const room = "conv_room";

  it("names the situation and opens a card with no message for a picked Zof row", async () => {
    useChatStore.setState({ conversationId: room, blocks: [] });
    const { result } = renderHook(() => useZofMentionInvite(room), { wrapper });
    await waitFor(() => expect(result.current.situation).toBe("server"));

    act(() => result.current.openInvite("server"));

    expect(useZofThirdEyeStore.getState().invites[room]).toEqual([
      expect.objectContaining({ text: "", situation: "server" }),
    ]);
  });

  it("keeps one card per situation: picking again re-shows it, even after Not now", () => {
    useChatStore.setState({ conversationId: room, blocks: [] });
    const { result } = renderHook(() => useZofMentionInvite(room), { wrapper });

    act(() => result.current.openInvite("server"));
    act(() => result.current.openInvite("server"));
    expect(useZofThirdEyeStore.getState().invites[room]).toHaveLength(1);

    const id = useZofThirdEyeStore.getState().invites[room]![0]!.id;
    act(() => collapseThirdEyeInvite(room, id));
    act(() => result.current.openInvite("server"));
    expect(useZofThirdEyeStore.getState().invites[room]).toEqual([
      expect.objectContaining({ id, text: "", collapsed: false }),
    ]);
  });

  it("fails open while availability is unknown", () => {
    mocks.info = FALLBACK_SERVER_INFO;
    const { result } = renderHook(() => useZofMentionInvite(room), { wrapper });
    expect(result.current.situation).toBeNull();
  });
});
