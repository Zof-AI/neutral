import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AnyBlock } from "@/lib/blocks";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import * as identity from "@/lib/identity";
import { useChatStore } from "@/store/chatStore";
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

function zofPost(id: string, text: string): AnyBlock {
  return {
    type: "text_done",
    ctx: {
      agent: null,
      depth: 0,
      turn: 0,
      timestamp: 0,
      responseId: `zof_speaker_${id}`,
      itemId: id,
    },
    fullText: text,
    hasCodeBlocks: false,
  };
}

function mockServer(
  members: Record<string, unknown> = baseMembers,
  land: () => Response = () => Response.json({ landing: true }, { status: 202 }),
) {
  return vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) => {
    if (path === `/v1/sessions/${ROOM}/members`) return Response.json(members);
    if (path === LAND_PATH) return land();
    return new Response(null, { status: 404 });
  });
}

function renderButton(flag = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={info(flag)}>
        <RoomLandButton sessionId={ROOM} />
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

const landCalls = (fetch: ReturnType<typeof mockServer>) =>
  fetch.mock.calls.filter(([path]) => path === LAND_PATH);

function addBlocks(...blocks: AnyBlock[]) {
  act(() => {
    useChatStore.setState((state) => ({ blocks: [...state.blocks, ...blocks] }));
  });
}

beforeEach(() => {
  useChatStore.setState({ conversationId: ROOM, blocks: [zofPost("old", "Land didn't run.")] });
});

afterEach(() => {
  cleanup();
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

  it("runs, then shows landed when Zof posts the landing", async () => {
    const fetch = mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await waitFor(() => expect(landCalls(fetch)).toHaveLength(1));
    expect(landCalls(fetch)[0]?.[1]).toMatchObject({ method: "POST" });
    expect(await screen.findByText("Zof is checking the combined work…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Land" })).toBeDisabled();
    // Zof's other messages during the check don't end it.
    addBlocks(zofPost("progress", "Checking the combined change."));
    expect(screen.getByRole("button", { name: "Land" })).toBeDisabled();
    addBlocks(zofPost("done", "Leila Arden landed frontend's work after Zof's check."));
    expect(await screen.findByText("Landed after Zof's check.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("shows Zof's sentence when Land doesn't run after the check", async () => {
    mockServer();
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    await screen.findByText("Zof is checking the combined work…");
    const sentence = "Land didn't run because the combined change failed Zof's check.";
    addBlocks(zofPost("failed", sentence));
    expect(await screen.findByRole("alert")).toHaveTextContent(sentence);
    expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("shows the server's sentence on a 409", async () => {
    const sentence = "Land needs Zof's check. Invite Zof to this room first.";
    mockServer(baseMembers, () =>
      Response.json({ error: { code: "conflict", message: sentence } }, { status: 409 }),
    );
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(sentence);
    expect(screen.getByRole("button", { name: "Land" })).toBeEnabled();
  });

  it("asks to try again in a moment on a 503, and lets you retry", async () => {
    let calls = 0;
    const fetch = mockServer(baseMembers, () => {
      calls += 1;
      return calls === 1
        ? new Response(JSON.stringify({ error: { message: "busy" } }), {
            status: 503,
            headers: { "Retry-After": "5" },
          })
        : Response.json({ landing: true }, { status: 202 });
    });
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Land" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Land couldn't start. Try again in a moment.",
    );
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
});
