import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import * as identity from "@/lib/identity";
import { parseEvent } from "@/lib/sse";
import { handleSessionEvent, initChatStore } from "@/store/chatStore";
import { RoomMembersButton, RoomOverlapWarning, RoomTypingIndicator } from "./RoomMembers";

vi.mock("@/shell/RoomWorkView", () => ({ RoomWorkView: () => null }));

const ROOM = "conv_room";
const collaborationOn = { features: { room_collaboration: true } } as unknown as ServerInfo;
const collaborationOff = { features: { room_collaboration: false } } as unknown as ServerInfo;

const members = {
  people: [
    { id: "u1", name: "Leila Arden", role: "owner" },
    { id: "u2", name: "Theo Vale", role: "member" },
  ],
  agents: [
    {
      key: "claude-code",
      name: "Claude Code",
      harness: "claude-native",
      agent_name: "claude-native-ui",
      status: "idle",
      default: true,
      added_by: "u1",
      added_by_name: "Leila Arden",
      session_id: ROOM,
      removable: false,
    },
    {
      key: "codex",
      name: "Codex",
      harness: "codex-native",
      agent_name: "codex-native-ui",
      status: "working",
      default: false,
      added_by: "u2",
      added_by_name: "Theo Vale",
      session_id: null,
      removable: true,
    },
  ],
  zof: true,
  addable: [
    { harness: "claude-native", name: "Claude Code" },
    { harness: "codex-native", name: "Codex" },
  ],
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function renderButton(
  props: { compact?: boolean } = {},
  info = collaborationOn,
  entry = `/c/${ROOM}`,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={info}>
        <MemoryRouter initialEntries={[entry]}>
          <TooltipProvider>
            <RoomMembersButton sessionId={ROOM} {...props} />
          </TooltipProvider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

async function openPanel() {
  fireEvent.click(await screen.findByTestId("room-members-trigger"));
  return screen.findByTestId("room-members-panel");
}

/** The member list, opened again only if a dialog closed it. */
async function shownPanel() {
  return screen.queryByTestId("room-members-panel") ?? openPanel();
}

describe("RoomMembersButton", () => {
  it("opens the bring-in review the command line linked to, and Cancel closes it", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) =>
      String(path).endsWith("/bring-in/preview")
        ? Response.json({ brief: "Brought-in work", same_repo: true, files: [], withheld: [] })
        : Response.json(members),
    );
    renderButton({}, collaborationOn, `/c/${ROOM}?bring=codex&session=c-1&host=host_mine`);

    expect(await screen.findByTestId("room-bring-in-dialog")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByTestId("room-bring-in-dialog")).toBeNull());
  });

  describe("hand off", () => {
    // The viewer added Codex, so the server shows them its session.
    const handable = {
      ...members,
      agents: [members.agents[0], { ...members.agents[1], status: "idle", session_id: "s_codex" }],
    };

    it("offers Hand off only for an agent the viewer added, with collaboration on", async () => {
      vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(handable));
      renderButton();
      const panel = await openPanel();
      expect(within(panel).getAllByRole("button", { name: /^Hand off/ })).toHaveLength(1);
      expect(within(panel).getByRole("button", { name: "Hand off Codex" })).toBeEnabled();
    });

    it("hides Hand off when collaboration is off", async () => {
      vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(handable));
      renderButton({}, collaborationOff);
      const panel = await openPanel();
      expect(within(panel).queryByRole("button", { name: /^Hand off/ })).toBeNull();
    });

    it("marks an agent that handed off and offers it no second hand-off", async () => {
      const done = {
        ...handable,
        agents: [members.agents[0], { ...handable.agents[1], idle: true }],
      };
      vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(done));
      renderButton();
      const panel = await openPanel();
      expect(within(panel).getAllByTestId("room-agent")[2]).toHaveTextContent(
        "Handed off · added by Theo Vale",
      );
      expect(within(panel).queryByRole("button", { name: /^Hand off/ })).toBeNull();
    });

    it.each([false, true])(
      "opens the dialog with the server's brief, compact: %s",
      async (compact) => {
        vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) =>
          String(path).includes("/handoff")
            ? Response.json({ brief: "Goal", chars: 4, tokens: 1 })
            : Response.json(handable),
        );
        renderButton({ compact });
        const panel = await openPanel();
        fireEvent.click(within(panel).getByRole("button", { name: "Hand off Codex" }));
        const dialog = await screen.findByTestId("room-handoff-dialog");
        expect(within(dialog).getByText("Hand off Codex's work")).toBeInTheDocument();
        expect(
          await within(dialog).findByRole("textbox", { name: "Brief for the next agent" }),
        ).toHaveValue("Goal");
      },
    );
  });

  it("keeps the list open behind Land's dialog, so a refusal after the OK is seen", async () => {
    const sentence = "The work changed since you looked, so nothing landed. Press Land again.";
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) => {
      if (String(path).endsWith("/land/preview"))
        return Response.json({
          confirm: "ok-1",
          // The server always sends a default commit message; Land stays off without one.
          message: "Land the agents' work",
          agents: [],
          files: 1,
          added: 1,
          removed: 0,
        });
      if (String(path).endsWith("/land"))
        return Response.json({ error: { code: "conflict", message: sentence } }, { status: 409 });
      return Response.json({ ...members, zof: false, can_manage: true });
    });
    renderButton({ compact: true });
    const panel = await openPanel();
    fireEvent.click(within(panel).getByRole("button", { name: "Land" }));
    const dialog = await screen.findByTestId("room-land-confirm");
    await waitFor(() => expect(dialog).toContainElement(document.activeElement as HTMLElement));
    fireEvent.click(within(dialog).getByRole("button", { name: "Land" }));
    expect(await within(panel).findByText(sentence)).toBeVisible();
    expect(screen.getByTestId("room-members-panel")).toBe(panel);
  });

  it("renders nothing when the server has no shared rooms", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(new Response(null, { status: 404 }));
    const { container } = renderButton();
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(`/v1/sessions/${ROOM}/members`, {
        signal: expect.any(AbortSignal),
      }),
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("gives way in a narrow header, the summary first, so Land beside it stays visible", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(members));
    renderButton();
    const trigger = await screen.findByTestId("room-members-trigger");
    expect(trigger).toHaveClass("min-w-0", "shrink");
    expect(trigger).not.toHaveClass("shrink-0");
    expect(await screen.findByText("2 people · 3 agents")).toHaveClass(
      "hidden",
      "truncate",
      "@[44rem]/chat-header:inline",
    );
  });

  it("counts people and agents, Zof included, and lists each member", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(members));
    renderButton();
    expect(await screen.findByText("2 people · 3 agents")).toBeInTheDocument();
    const panel = await openPanel();
    expect(
      within(panel)
        .getAllByTestId("room-person")
        .map((row) => row.textContent),
    ).toEqual(["LALeila Ardenowner", "TVTheo Vale"]);
    expect(
      within(panel)
        .getAllByTestId("room-agent")
        .map((row) => row.textContent),
    ).toEqual([
      "Zof",
      // Its owner sees its session, so may switch it.
      "Claude CodedefaultIdle · added by Leila ArdenSwitch",
      "CodexWorking · added by Theo ValeRemove",
    ]);
    expect(within(panel).getAllByRole("button", { name: /^Remove/ })).toHaveLength(1);
  });

  it("moves the default badge and the Switch control to the agent the room switched to", async () => {
    const [own, codex] = members.agents;
    const switched = {
      ...members,
      agents: [
        { ...own, idle: true, handed_to: "codex" },
        { ...codex, status: "idle", added_by: "u1", session_id: "s_codex" },
      ],
    };
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(switched));
    renderButton();
    const panel = await openPanel();
    expect(
      within(panel)
        .getAllByTestId("room-agent")
        .map((row) => row.textContent),
    ).toEqual([
      "Zof",
      "Claude CodeHanded off · added by Leila Arden",
      "CodexdefaultIdle · added by Theo ValeSwitchRemove",
    ]);
  });

  it("adds and removes agents, then reads the members again", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_path, init) =>
        init?.method === "POST"
          ? Response.json(members.agents[1], { status: 201 })
          : init?.method === "DELETE"
            ? new Response(null, { status: 204 })
            : Response.json(members),
      );
    renderButton();
    const panel = await openPanel();
    const deletes = () => fetch.mock.calls.filter(([, init]) => init?.method === "DELETE");
    // Removing asks first; Cancel changes nothing.
    fireEvent.click(within(panel).getByRole("button", { name: "Remove Codex" }));
    let confirm = await screen.findByRole("dialog", { name: "Remove Codex?" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(deletes()).toHaveLength(0);
    fireEvent.click(within(await shownPanel()).getByRole("button", { name: "Remove Codex" }));
    confirm = await screen.findByRole("dialog", { name: "Remove Codex?" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(`/v1/sessions/${ROOM}/agents/codex`, { method: "DELETE" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    const reads = () =>
      fetch.mock.calls.filter(([path]) => path === `/v1/sessions/${ROOM}/members`).length;
    fireEvent.click(within(await shownPanel()).getByRole("button", { name: "Add agent" }));
    const beforeAdd = reads();
    fireEvent.click(within(await shownPanel()).getByRole("button", { name: "Codex" }));
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(`/v1/sessions/${ROOM}/agents`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ harness: "codex-native" }),
      }),
    );
    // The list is read again once the agent is added.
    await waitFor(() => expect(reads()).toBeGreaterThan(beforeAdd));
  });

  it("shows the server's reason when adding fails", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (_path, init) =>
      init?.method === "POST"
        ? Response.json(
            { error: { code: "agent_limit", message: "This room already has Codex." } },
            { status: 409 },
          )
        : Response.json(members),
    );
    renderButton();
    const panel = await openPanel();
    fireEvent.click(within(panel).getByRole("button", { name: "Add agent" }));
    fireEvent.click(within(panel).getByRole("button", { name: "Codex" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "This room already has Codex.",
    );
  });
});

describe("on phones and tablets", () => {
  const managed = { ...members, settings: { push: false, base: null }, can_manage: true };

  it("opens people, agents, Add agent and Land from the count", async () => {
    let landed = 0;
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) => {
      if (!String(path).endsWith("/land")) return Response.json(managed);
      landed += 1;
      return Response.json(
        { landing: true, land_id: "run-1", started_at: "2026-12-15T10:00:00Z" },
        { status: 202 },
      );
    });
    renderButton({ compact: true });
    const trigger = await screen.findByRole("button", {
      name: "Room members: 2 people · 3 agents",
    });
    expect(trigger).toHaveTextContent("5");
    let panel = await openPanel();
    expect(within(panel).getAllByTestId("room-person")).toHaveLength(2);
    expect(within(panel).getAllByTestId("room-agent")).toHaveLength(3);
    expect(within(panel).getByRole("button", { name: "Add agent" })).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "Land" }));
    await within(panel).findByText("Zof is checking the combined work…");
    expect(landed).toBe(1);

    // Closing the list doesn't lose the run it is waiting for.
    fireEvent.click(trigger);
    await waitFor(() => expect(screen.queryByTestId("room-members-panel")).toBeNull());
    panel = await openPanel();
    expect(within(panel).getByText("Zof is checking the combined work…")).toBeInTheDocument();
  });

  it("leaves Land in the header when there is room for it", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(managed));
    renderButton();
    const panel = await openPanel();
    expect(within(panel).queryByRole("button", { name: "Land" })).toBeNull();
  });
});

it("opens an agent's own session for the person who can", async () => {
  const [claude, codex] = members.agents;
  vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
    Response.json({ ...members, agents: [claude, { ...codex, session_id: "conv_codex" }] }),
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <TooltipProvider>
          <RoomMembersButton sessionId={ROOM} />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const panel = await openPanel();
  expect(
    within(panel)
      .getAllByRole("link")
      .map((link) => [link.textContent, link.getAttribute("href")]),
  ).toEqual([["Codex", "/c/conv_codex"]]);
});

describe("choosing an agent to add", () => {
  async function openChoices(addable: object[], post = vi.fn()) {
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (_path, init) => {
      if (init?.method !== "POST") return Response.json({ ...members, addable });
      post(JSON.parse(String(init.body)));
      return Response.json(members.agents[1], { status: 201 });
    });
    renderButton();
    const panel = await openPanel();
    fireEvent.click(within(panel).getByRole("button", { name: "Add agent" }));
    return panel;
  }

  it("says what Codex asks in a Manual room, and still adds it", async () => {
    const note =
      "Codex asks before every edit; read-only commands like listing files run without asking.";
    const post = vi.fn();
    const panel = await openChoices([{ harness: "codex-native", name: "Codex", note }], post);
    const choice = within(panel).getByText(note).closest("button");
    expect(choice).toBeEnabled();
    fireEvent.click(choice!);
    await waitFor(() => expect(post).toHaveBeenCalledWith({ harness: "codex-native" }));
  });

  it("shows each agent's own logo", async () => {
    const panel = await openChoices([
      { harness: "opencode-native", name: "OpenCode" },
      { harness: "cursor-native", name: "Cursor" },
      { harness: "pi-native", name: "Pi" },
    ]);
    const logos = ["OpenCode", "Cursor", "Pi"].map((name) =>
      within(panel)
        .getByRole("button", { name })
        .querySelector("[data-harness-icon]")
        ?.getAttribute("data-harness-icon"),
    );
    expect(logos).toEqual(["opencode", "cursor", "pi"]);
  });

  it("disables one the room's computer can't run and says why", async () => {
    const panel = await openChoices([
      { harness: "cursor-native", name: "Cursor", blocked: "Not installed on Laptop" },
      { harness: "codex-native", name: "Codex", blocked: null },
    ]);
    expect(
      within(panel).getByRole("button", { name: /^Cursor\s*Not installed on Laptop$/ }),
    ).toBeDisabled();
    expect(within(panel).getByRole("button", { name: "Codex" })).toBeEnabled();
  });

  it("reads what can be added again each time the panel opens", async () => {
    let blocked: string | null = "Not installed on Laptop";
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async () =>
      Response.json({
        ...members,
        addable: [{ harness: "cursor-native", name: "Cursor", blocked }],
      }),
    );
    renderButton();
    await screen.findByTestId("room-members-trigger");
    blocked = null;
    const panel = await openPanel();
    fireEvent.click(within(panel).getByRole("button", { name: "Add agent" }));
    await waitFor(() =>
      expect(within(panel).getByRole("button", { name: "Cursor" })).toBeEnabled(),
    );
  });

  it("adds the agent under the name typed", async () => {
    const post = vi.fn();
    const panel = await openChoices([{ harness: "codex-native", name: "Codex" }], post);
    fireEvent.change(within(panel).getByRole("textbox", { name: "Agent name (optional)" }), {
      target: { value: " frontend " },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Codex" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith({ harness: "codex-native", name: "frontend" }),
    );
  });
});

describe("sharing work through the remote", () => {
  it("is shown only to the room's owner or managers", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(members));
    renderButton();
    const panel = await openPanel();
    expect(within(panel).queryByRole("switch")).toBeNull();
  });

  it("turns sharing on, then reads the members again", async () => {
    const managed = { ...members, settings: { push: false, base: null }, can_manage: true };
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_path, init) =>
        init?.method === "PATCH"
          ? Response.json({ push: true, base: null })
          : Response.json(managed),
      );
    renderButton();
    const panel = await openPanel();
    const toggle = within(panel).getByRole("switch", { name: "Share work through the remote" });
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(`/v1/sessions/${ROOM}/room-settings`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ push: true }),
      }),
    );
    await waitFor(() =>
      expect(
        fetch.mock.calls.filter(([path]) => path === `/v1/sessions/${ROOM}/members`),
      ).toHaveLength(3),
    );
  });
});

describe("RoomOverlapWarning", () => {
  function renderWarning(text: string, work: unknown) {
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) =>
      String(path).endsWith("/agents/work") ? Response.json(work) : Response.json(members),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={client}>
        <RoomOverlapWarning sessionId={ROOM} text={text} />
      </QueryClientProvider>,
    );
  }

  it("warns before a tag sends an agent into another agent's file", async () => {
    renderWarning("@Codex, fix web/src/pay.ts", {
      paths: { "claude-code": ["web/src/pay.ts"] },
      conflicts: null,
    });
    expect(await screen.findByTestId("room-overlap")).toHaveTextContent(
      "Claude Code is already changing web/src/pay.ts.",
    );
  });

  it("stays quiet when nothing overlaps", async () => {
    const { container } = renderWarning("@Codex, fix api/x.py", {
      paths: { "claude-code": ["web/src/pay.ts"] },
      conflicts: null,
    });
    await waitFor(() => expect(identity.authenticatedFetch).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});

describe("RoomTypingIndicator", () => {
  it("follows the members' status, then the room's live agent status events", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async () => Response.json(members));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(client);
    render(
      <QueryClientProvider client={client}>
        <RoomTypingIndicator sessionId={ROOM} />
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("room-typing")).toHaveTextContent("Codex is typing…");

    const status = (agent_key: string, value: string, conversation_id = ROOM) => {
      const event = parseEvent("room.agent_status", {
        conversation_id,
        agent_key,
        agent_name: agent_key,
        status: value,
      });
      expect(event).not.toBeNull();
      act(() => handleSessionEvent(event!, ROOM));
    };
    // The query cache tells its readers on the next tick.
    const typing = async (text: string) =>
      waitFor(() => expect(screen.getByTestId("room-typing")).toHaveTextContent(text));
    status("claude-code", "working");
    await typing("Claude Code and Codex are typing…");
    // A frame about another room leaves this one alone.
    status("claude-code", "idle", "conv_other");
    status("codex", "idle");
    await typing("Claude Code is typing…");
    status("claude-code", "idle");
    await waitFor(() => expect(screen.queryByTestId("room-typing")).toBeNull());
    expect(parseEvent("room.agent_status", { conversation_id: ROOM, agent_key: "x" })).toBeNull();
  });

  it("re-reads the members when the room says they changed", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async () => Response.json(members));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(client);
    render(
      <QueryClientProvider client={client}>
        <RoomTypingIndicator sessionId={ROOM} />
      </QueryClientProvider>,
    );
    await screen.findByTestId("room-typing");
    const event = parseEvent("room.members_changed", { conversation_id: ROOM });
    act(() => handleSessionEvent(event!, ROOM));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  });
});

describe("the room's work on phones and tablets", () => {
  const managed = { ...members, settings: { push: false, base: null }, can_manage: true };

  it("opens the room's changes and activity over the screen", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(managed));
    renderButton({ compact: true });
    const panel = await openPanel();
    fireEvent.click(within(panel).getByRole("button", { name: "Changes and activity" }));
    expect(await screen.findByRole("dialog", { name: "Changes and activity" })).toBeInTheDocument();
  });
});
