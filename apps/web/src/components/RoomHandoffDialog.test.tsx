import {
  focusManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as identity from "@/lib/identity";
import type { RoomAgent, RoomAgentChoice } from "@/lib/roomMembers";
import { RoomHandoffDialog } from "./RoomHandoffDialog";

const ROOM = "conv_room";
const DRAFT_PATH = `/v1/sessions/${ROOM}/agents/codex/handoff`;

const codex: RoomAgent = {
  key: "codex",
  name: "Codex",
  harness: "codex-native",
  status: "idle",
  isDefault: false,
  addedByName: "Theo Vale",
  removable: true,
  canHandOff: true,
  handedOff: false,
};

const addable = [
  { harness: "codex-native", name: "Codex" },
  { harness: "claude-native", name: "Claude Code" },
];

const refusal = (message: string, status = 409) =>
  Response.json({ error: { code: "conflict", message } }, { status });

function serve(
  post: () => Response = () => Response.json(codex, { status: 201 }),
  draft: (withDiff: boolean) => Response = (withDiff) =>
    Response.json({ brief: withDiff ? "Goal\nDiff" : "Goal", chars: 4, tokens: 1 }),
  models: (url: string) => Response = () => Response.json({ models: [] }),
) {
  return vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path, init) => {
    const url = String(path);

    if (init?.method === "POST") return post();
    if (url.startsWith(`${DRAFT_PATH}/models`)) return models(url);
    if (url.startsWith(DRAFT_PATH)) return draft(url.endsWith("with_diff=true"));
    return new Response(null, { status: 404 });
  });
}

function renderDialog(onOpenChange = vi.fn(), choices: RoomAgentChoice[] = addable) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <RoomHandoffDialog
        open
        onOpenChange={onOpenChange}
        sessionId={ROOM}
        agent={codex}
        addable={choices}
      />
    </QueryClientProvider>,
  );
  return onOpenChange;
}

const brief = () => screen.findByRole("textbox", { name: "Brief for the next agent" });
const start = () => screen.getByRole("button", { name: "Start" });

afterEach(() => {
  cleanup();
  onlineManager.setOnline(true);
  focusManager.setFocused(undefined);
  vi.restoreAllMocks();
});

describe("RoomHandoffDialog", () => {
  it("shows the server's brief with its size, and updates the size while editing", async () => {
    serve();
    renderDialog();
    expect(await brief()).toHaveValue("Goal");
    expect(screen.getByText("4 characters · about 1 tokens")).toBeInTheDocument();
    fireEvent.change(await brief(), { target: { value: "x".repeat(4210) } });
    expect(screen.getByText("4,210 characters · about 1,053 tokens")).toBeInTheDocument();
    expect(start()).toBeEnabled();
  });

  it("disables Start over the cap and says why", async () => {
    serve();
    renderDialog();
    fireEvent.change(await brief(), { target: { value: "x".repeat(12_001) } });
    expect(start()).toBeDisabled();
    expect(screen.getByText(/Shorten the brief to 12,000 characters/)).toBeInTheDocument();
  });

  it("disables Start for an empty brief", async () => {
    serve();
    renderDialog();
    fireEvent.change(await brief(), { target: { value: "  " } });
    expect(start()).toBeDisabled();
    expect(screen.getByText("Write a brief for the next agent.")).toBeInTheDocument();
  });

  it("asks for the full diff when the box is ticked", async () => {
    serve();
    renderDialog();
    expect(await brief()).toHaveValue("Goal");
    fireEvent.click(screen.getByRole("checkbox", { name: "Include the full diff" }));
    await waitFor(async () => expect(await brief()).toHaveValue("Goal\nDiff"));
  });

  it("never replaces an edited brief until the person resets it", async () => {
    serve();
    renderDialog();
    fireEvent.change(await brief(), { target: { value: "My edits" } });
    const box = screen.getByRole("checkbox", { name: "Include the full diff" });
    expect(box).toBeDisabled();
    expect(await brief()).toHaveValue("My edits");
    fireEvent.click(screen.getByRole("button", { name: "Reset brief" }));
    expect(await brief()).toHaveValue("Goal");
    expect(box).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Reset brief" })).toBeNull();
  });

  it("keeps the edits when the connection drops and returns, or the window is refocused", async () => {
    let drafts = 0;
    serve(undefined, () => Response.json({ brief: `Goal ${++drafts}`, chars: 6, tokens: 2 }));
    renderDialog();
    fireEvent.change(await brief(), { target: { value: "My edits" } });
    await act(async () => {
      onlineManager.setOnline(false);
      onlineManager.setOnline(true);
      focusManager.setFocused(false);
      focusManager.setFocused(true);
      await new Promise((done) => {
        setTimeout(done, 20);
      });
    });
    expect(await brief()).toHaveValue("My edits");
    expect(drafts).toBe(1);
  });

  it("offers Try again when the draft fails, e.g. while the computer wakes up", async () => {
    let drafts = 0;
    serve(undefined, () =>
      ++drafts === 1
        ? refusal("The room's computer is waking up. Try again in a moment.", 503)
        : Response.json({ brief: "Goal", chars: 4, tokens: 1 }),
    );
    renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await waitFor(async () => expect(await brief()).toHaveValue("Goal"));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(start()).toBeEnabled();
  });

  it("says the agent stops taking work, as the server closes its session", async () => {
    serve();
    renderDialog();
    expect(await brief()).toBeInTheDocument();
    expect(screen.getByText(/Codex stays listed but takes no more work/)).toBeInTheDocument();
  });

  it("switches the room's own agent through the same Start, and says what changes", async () => {
    const own: RoomAgent = { ...codex, isDefault: true, removable: false };
    const fetch = serve();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <RoomHandoffDialog
          open
          onOpenChange={vi.fn()}
          sessionId={ROOM}
          agent={own}
          addable={addable}
        />
      </QueryClientProvider>,
    );
    expect(
      await screen.findByRole("heading", { name: /Switch Codex to another agent/ }),
    ).toBeVisible();
    expect(screen.getByText(/Untagged messages go to Claude Code from now on/)).toBeInTheDocument();
    fireEvent.change(await brief(), { target: { value: "Edited goal" } });
    fireEvent.click(start());
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(DRAFT_PATH, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ harness: "claude-native", brief: "Edited goal", with_diff: false }),
      }),
    );
  });

  it("offers only the models the room's computer confirms, and starts with the one picked", async () => {
    const asked: string[] = [];
    const fetch = serve(undefined, undefined, (url) => {
      asked.push(url);
      return Response.json({ models: [{ id: "opus-x", name: "Opus X" }] });
    });
    renderDialog();
    expect(await brief()).toHaveValue("Goal");
    expect(asked).toEqual([`${DRAFT_PATH}/models?harness=claude-native`]);
    const picker = await screen.findByRole("combobox", { name: "Model" });
    expect(picker).toHaveTextContent("Default model");
    fireEvent.keyDown(picker, { key: "Enter" });
    fireEvent.keyDown(await screen.findByRole("option", { name: "Opus X" }), { key: "Enter" });
    await waitFor(() => expect(picker).toHaveTextContent("Opus X"));
    fireEvent.click(start());
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(DRAFT_PATH, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          harness: "claude-native",
          brief: "Goal",
          with_diff: false,
          model: "opus-x",
        }),
      }),
    );
  });

  it("keeps the default model, and says why, when the computer can't list its models", async () => {
    serve(undefined, undefined, () => refusal("This room's computer is offline."));
    renderDialog();
    expect(await brief()).toHaveValue("Goal");
    expect(
      await screen.findByText("Only the default model: This room's computer is offline."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Model" })).toBeNull();
    expect(start()).toBeEnabled();
  });

  it("shows why the draft was refused and offers no Start", async () => {
    serve(undefined, () =>
      refusal("Only Theo Vale, who added this agent, can hand off its work.", 403),
    );
    renderDialog();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Only Theo Vale, who added this agent, can hand off its work.",
    );
    expect(start()).toBeDisabled();
  });

  it("starts the other kind of agent by default with the edited brief, then closes", async () => {
    const fetch = serve();
    const onOpenChange = renderDialog();
    fireEvent.change(await brief(), { target: { value: "Edited goal" } });
    fireEvent.click(start());
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(fetch).toHaveBeenCalledWith(DRAFT_PATH, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ harness: "claude-native", brief: "Edited goal", with_diff: false }),
    });
  });

  it("starts on an agent that is ready, never one that can't run here", async () => {
    serve();
    renderDialog(vi.fn(), [
      { harness: "claude-native", name: "Claude Code", blocked: "Not signed in on studio" },
      { harness: "codex-native", name: "Codex" },
    ]);
    expect(await brief()).toHaveValue("Goal");
    expect(screen.getByRole("combobox")).toHaveTextContent("Codex");
    expect(start()).toBeEnabled();
  });

  it("offers no Start when no agent is ready", async () => {
    serve();
    renderDialog(vi.fn(), [
      { harness: "claude-native", name: "Claude Code", blocked: "Not installed on studio" },
    ]);
    expect(await brief()).toHaveValue("Goal");
    expect(start()).toBeDisabled();
  });

  describe("while the agent still runs a command", () => {
    const sentence = "Codex still has a command running: npm run build. Handing off would stop it.";
    const running = () =>
      Response.json(
        { error: { code: "background_work_running", message: sentence } },
        { status: 409 },
      );
    const posts = (fetch: ReturnType<typeof serve>) =>
      fetch.mock.calls
        .filter(([, init]) => init?.method === "POST")
        .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);

    const stopButton = () => screen.findByRole("button", { name: "Stop it and hand off" });
    const pressStop = async () => {
      const stop = await stopButton();
      await waitFor(() => expect(stop).toBeEnabled(), { timeout: 5000 });
      fireEvent.click(stop);
    };

    it("ignores a second tap on Start that lands on Stop", async () => {
      const fetch = serve(running);
      renderDialog();
      expect(await brief()).toHaveValue("Goal");
      fireEvent.click(start());
      const stop = await stopButton();
      expect(stop).toBeDisabled();
      fireEvent.click(stop);
      expect(posts(fetch)).toHaveLength(1);
    });

    it("says what runs, and Wait is the default and changes nothing", async () => {
      const fetch = serve(running);
      const onOpenChange = renderDialog();
      expect(await brief()).toHaveValue("Goal");
      fireEvent.click(start());
      expect(await screen.findByRole("alert")).toHaveTextContent(sentence);
      expect(screen.queryByRole("button", { name: "Start" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
      const wait = screen.getByRole("button", { name: "Wait" });
      await waitFor(() => expect(wait).toHaveFocus());
      fireEvent.click(wait);
      expect(onOpenChange).toHaveBeenCalledWith(false);
      expect(posts(fetch)).toHaveLength(1);
      expect(posts(fetch)[0]).not.toHaveProperty("stop_background");
    });

    it("stops it and hands off only once the person chooses to", async () => {
      let tries = 0;
      const fetch = serve(() =>
        ++tries === 1 ? running() : Response.json(codex, { status: 201 }),
      );
      const onOpenChange = renderDialog();
      fireEvent.change(await brief(), { target: { value: "My edits" } });
      fireEvent.click(start());
      await pressStop();
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(posts(fetch)[1]).toMatchObject({ brief: "My edits", stop_background: true });
    });

    it("goes back to Start when the second try is refused for another reason", async () => {
      let tries = 0;
      serve(() => (++tries === 1 ? running() : refusal("Codex is working.")));
      renderDialog();
      expect(await brief()).toHaveValue("Goal");
      fireEvent.click(start());
      await pressStop();
      await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Codex is working."));
      expect(start()).toBeEnabled();
    });
  });

  it("offers Wait or Stop while the agent is mid-turn, and stops the turn only when chosen", async () => {
    const sentence = "Codex is working on a turn. Handing off would stop it.";
    let tries = 0;
    const fetch = serve(() =>
      ++tries === 1
        ? Response.json({ error: { code: "agent_working", message: sentence } }, { status: 409 })
        : Response.json(codex, { status: 201 }),
    );
    const onOpenChange = renderDialog();
    expect(await brief()).toHaveValue("Goal");
    fireEvent.click(start());
    expect(await screen.findByRole("alert")).toHaveTextContent(sentence);
    const wait = screen.getByRole("button", { name: "Wait" });
    await waitFor(() => expect(wait).toHaveFocus());
    const stop = await screen.findByRole("button", { name: "Stop its turn and hand off" });
    await waitFor(() => expect(stop).toBeEnabled(), { timeout: 5000 });
    fireEvent.click(stop);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const bodies = fetch.mock.calls
      .filter(([, init]) => init?.method === "POST")
      .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);
    expect(bodies[0]).not.toHaveProperty("stop_turn");
    expect(bodies[1]).toMatchObject({ stop_turn: true });
    expect(bodies[1]).not.toHaveProperty("stop_background");
  });

  it("keeps Start and Cancel outside the scrolling body, so they stay in view", async () => {
    serve();
    renderDialog();
    expect(await brief()).toHaveValue("Goal");
    const body = screen.getByTestId("room-handoff-body");
    expect(body).toHaveClass("overflow-y-auto");
    expect(body).not.toContainElement(start());
    expect(body).not.toContainElement(screen.getByRole("button", { name: "Cancel" }));
  });

  it("keeps the dialog open with the server's reason when Start is refused", async () => {
    serve(() => refusal("Codex has a message waiting."));
    const onOpenChange = renderDialog();
    expect(await brief()).toHaveValue("Goal");
    fireEvent.click(start());
    expect(await screen.findByRole("alert")).toHaveTextContent("Codex has a message waiting.");
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(start()).toBeEnabled();
  });
});
