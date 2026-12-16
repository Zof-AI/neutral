import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as identity from "@/lib/identity";
import { roomMembersKey, type RoomMembers } from "@/lib/roomMembers";
import { FreeFlowButton } from "./FreeFlowButton";

const ROOM = "conv_room";

const members = {
  people: [{ id: "u1", name: "Leila Arden", role: "owner" }],
  agents: [
    {
      key: "claude-code",
      name: "Claude Code",
      harness: "claude-native",
      status: "idle",
      default: true,
      removable: false,
    },
    {
      key: "codex",
      name: "Codex",
      harness: "codex-native",
      status: "working",
      default: false,
      removable: true,
    },
  ],
  zof: true,
  addable: [{ harness: "claude-native", name: "Claude Code" }],
};
const withFlow = (free_flow: unknown) => ({ ...members, free_flow });
const running = { state: "running", turn: 2, max: 12, agent: "Codex" };

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function renderButton() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <FreeFlowButton sessionId={ROOM} />
    </QueryClientProvider>,
  );
}

async function openPanel() {
  fireEvent.click(await screen.findByTestId("free-flow-trigger"));
  return screen.findByTestId("free-flow-panel");
}

describe("FreeFlowButton", () => {
  it("shows Free Flow when idle and keeps Go disabled for a blank goal", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(members));
    renderButton();
    expect(await screen.findByRole("button", { name: "Free Flow" })).toBeInTheDocument();
    const panel = await openPanel();
    const go = within(panel).getByRole("button", { name: "Go" });
    expect(go).toBeDisabled();
    const goal = within(panel).getByRole("textbox", { name: "Free Flow goal" });
    expect(goal).toHaveAttribute("maxlength", "2000");
    fireEvent.change(goal, { target: { value: "   " } });
    expect(go).toBeDisabled();
    fireEvent.change(goal, { target: { value: "Ship it" } });
    expect(go).toBeEnabled();
  });

  it("starts from the goal, closes, and reads the members again", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_p, init) =>
        init?.method === "POST"
          ? Response.json({ state: "running", agents: ["Codex"] }, { status: 201 })
          : Response.json(members),
      );
    renderButton();
    const panel = await openPanel();
    fireEvent.change(within(panel).getByRole("textbox", { name: "Free Flow goal" }), {
      target: { value: "Ship the login page" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Go" }));
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(`/v1/sessions/${ROOM}/free-flow`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ goal: "Ship the login page" }),
      }),
    );
    await waitFor(() => expect(screen.queryByTestId("free-flow-panel")).toBeNull());
    await waitFor(() =>
      expect(
        fetch.mock.calls.filter(([path]) => path === `/v1/sessions/${ROOM}/members`),
      ).toHaveLength(2),
    );
  });

  it.each([
    ["Cmd", { metaKey: true }],
    ["Ctrl", { ctrlKey: true }],
  ])("submits with %s+Enter", async (_name, modifier) => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_p, init) =>
        init?.method === "POST" ? Response.json({}, { status: 201 }) : Response.json(members),
      );
    renderButton();
    const panel = await openPanel();
    const goal = within(panel).getByRole("textbox", { name: "Free Flow goal" });
    fireEvent.change(goal, { target: { value: "Fix the bug" } });
    fireEvent.keyDown(goal, { key: "Enter", ...modifier });
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(
        `/v1/sessions/${ROOM}/free-flow`,
        expect.objectContaining({ method: "POST" }),
      ),
    );
  });

  it("sends one request when Go is pressed twice while starting", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const fetch = vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (_p, init) => {
      if (init?.method !== "POST") return Response.json(members);
      await gate;
      return Response.json({}, { status: 201 });
    });
    renderButton();
    const panel = await openPanel();
    const goal = within(panel).getByRole("textbox", { name: "Free Flow goal" });
    fireEvent.change(goal, { target: { value: "Once only" } });
    const go = within(panel).getByRole("button", { name: "Go" });
    fireEvent.click(go);
    fireEvent.click(go);
    fireEvent.keyDown(goal, { key: "Enter", metaKey: true });
    release();
    await waitFor(() => expect(screen.queryByTestId("free-flow-panel")).toBeNull());
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("shows the turn while running and stops the run", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_p, init) =>
        init?.method === "DELETE"
          ? new Response(null, { status: 204 })
          : Response.json(withFlow(running)),
      );
    renderButton();
    expect(await screen.findByText("Turn 3 of 12")).toBeInTheDocument();
    const panel = await openPanel();
    expect(within(panel).getByText("Free Flow is running")).toBeInTheDocument();
    expect(within(panel).getByRole("progressbar")).toHaveStyle({ width: "25%" });
    expect(within(panel).queryByRole("button", { name: "Go" })).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: "Stop" }));
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(`/v1/sessions/${ROOM}/free-flow`, { method: "DELETE" }),
    );
  });

  it.each(["done", "stopped"])("is idle again once the run is %s", async (state) => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
      Response.json(withFlow({ ...running, state })),
    );
    renderButton();
    expect(await screen.findByRole("button", { name: "Free Flow" })).toBeInTheDocument();
    expect(screen.queryByText(/Turn \d+ of/)).toBeNull();
  });

  it("shows the server's reason when starting fails, and reads the members again", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_p, init) =>
        init?.method === "POST"
          ? Response.json(
              { error: { code: "conflict", message: "Free Flow needs at least two agents." } },
              { status: 409 },
            )
          : Response.json(members),
      );
    renderButton();
    const panel = await openPanel();
    fireEvent.change(within(panel).getByRole("textbox", { name: "Free Flow goal" }), {
      target: { value: "Go go" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Go" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "Free Flow needs at least two agents.",
    );
    await waitFor(() =>
      expect(
        fetch.mock.calls.filter(([path]) => path === `/v1/sessions/${ROOM}/members`),
      ).toHaveLength(2),
    );
  });

  it("renders nothing for a session that is not a room", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(Response.json({ error: { code: "not_found" } }, { status: 404 }));
    renderButton();
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(screen.queryByTestId("free-flow-trigger")).toBeNull();
  });

  it("shows Stopping… while the stop request is in flight", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (_p, init) => {
      if (init?.method !== "DELETE") return Response.json(withFlow(running));
      await gate;
      return new Response(null, { status: 204 });
    });
    renderButton();
    const panel = await openPanel();
    fireEvent.click(within(panel).getByRole("button", { name: "Stop" }));
    const stopping = await within(panel).findByRole("button", { name: "Stopping…" });
    expect(stopping).toBeDisabled();
    release();
  });

  it.each([
    ["done", "Done"],
    ["stopped", "Stopped"],
  ])("flashes %s when a run ends, then returns to idle", async (state, label) => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json(withFlow(running)));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <FreeFlowButton sessionId={ROOM} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Turn 3 of 12")).toBeInTheDocument();
    vi.useFakeTimers();
    const current = client.getQueryData<RoomMembers>(roomMembersKey(ROOM))!;
    act(() => {
      client.setQueryData(roomMembersKey(ROOM), {
        ...current,
        freeFlow: { state, turn: 12, max: 12 },
      });
      vi.advanceTimersByTime(0);
    });
    expect(screen.getByTestId("free-flow-trigger")).toHaveTextContent(label);
    act(() => {
      vi.advanceTimersByTime(1300);
    });
    expect(screen.getByTestId("free-flow-trigger")).toHaveTextContent("Free Flow");
  });

  it("does not flash for a run that is already done on first load", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
      Response.json(withFlow({ ...running, state: "done" })),
    );
    renderButton();
    const trigger = await screen.findByTestId("free-flow-trigger");
    expect(trigger).toHaveTextContent("Free Flow");
    expect(trigger).not.toHaveTextContent("Done");
  });

  describe("when the session changes (no parent key)", () => {
    const setup = (roomA: unknown) => {
      vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) =>
        Response.json(String(path).includes("conv_a") ? roomA : members),
      );
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const view = (id: string) => (
        <QueryClientProvider client={client}>
          <FreeFlowButton sessionId={id} />
        </QueryClientProvider>
      );
      return { view, ...render(view("conv_a")) };
    };

    it("closes the popover and clears the typed goal", async () => {
      const { view, rerender } = setup(members);
      const panel = await openPanel();
      fireEvent.change(within(panel).getByRole("textbox", { name: "Free Flow goal" }), {
        target: { value: "Half typed" },
      });
      rerender(view("conv_b"));
      await waitFor(() => expect(screen.queryByTestId("free-flow-panel")).toBeNull());
      fireEvent.click(await screen.findByTestId("free-flow-trigger"));
      const next = await screen.findByTestId("free-flow-panel");
      expect(within(next).getByRole("textbox", { name: "Free Flow goal" })).toHaveValue("");
    });

    it("does not flash Done for a run that belonged to the other room", async () => {
      const { view, rerender } = setup(withFlow(running));
      expect(await screen.findByText("Turn 3 of 12")).toBeInTheDocument();
      rerender(view("conv_b"));
      const trigger = await screen.findByTestId("free-flow-trigger");
      // The flash lasts 1.2s, so a short settle is enough to catch a false one.
      await act(async () => {
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 100);
        });
      });
      expect(trigger).not.toHaveTextContent(/Done|Stopped/);
    });
  });

  it("renders nothing while rooms are off", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
      Response.json({ ...members, addable: [], free_flow: null }),
    );
    const { container } = renderButton();
    await waitFor(() => expect(identity.authenticatedFetch).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
