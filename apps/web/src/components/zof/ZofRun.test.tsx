import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const fetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/identity")>()),
  authenticatedFetch: fetchMock,
}));
const viewerId = vi.hoisted(() => ({ current: "asker" }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => viewerId.current }));
const live = vi.hoisted(() => ({ end: () => {} }));
vi.mock("./ZofLiveView", () => ({
  ZofLiveView: ({ onEnded }: { onEnded: () => void }) => {
    live.end = onEnded;
    return <div data-testid="live-view" />;
  },
}));

const { ZofRoomRunCard, ZofRunAnswerView, ZofRunLauncher, ZofRunWatch } = await import("./ZofRun");
const { renderWithQueryClient } = await import("@/test/renderWithQueryClient");
const { readZofRunAnswer, readZofRunResult } = await import("@/lib/zofRuns");

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => {
  cleanup();
  fetchMock.mockReset();
});

const row = (id: string, name: string, extra: object = {}) => ({
  routine_id: id,
  name,
  site: "shop.example.test",
  environment: "staging",
  last_result: "Passed",
  paused: false,
  can_run: true,
  ...extra,
});

describe("ZofRunLauncher", () => {
  it("offers the website routines, ones with only a plan last, and starts the picked one", async () => {
    fetchMock
      .mockResolvedValueOnce(
        json(200, {
          truncated: false,
          routines: [
            row("jrn_d", "No steps yet", { can_run: false, last_result: undefined }),
            row("jrn_a", "Checkout"),
            row("jrn_b", "Sign in", { paused: true, last_result: undefined }),
            row("jrn_c", "Ledger", { target: "desktop" }),
          ],
        }),
      )
      .mockResolvedValueOnce(
        json(200, {
          outcome: "started",
          message: "Started.",
          run_id: "jrun_1",
          run_kind: "routine",
          label: "Run Checkout",
        }),
      )
      .mockResolvedValueOnce(
        json(200, {
          state: "failed",
          summary: "The button was gone.",
          failures: ["Failed at step 3: Click"],
        }),
      );
    renderWithQueryClient(<ZofRunLauncher kind="routine" />);
    await screen.findByRole("radio", { name: /Checkout/ });
    expect(fetchMock.mock.calls[0]![0]).toBe("/v1/zof/routines");
    const names = screen.getAllByRole("radio").map((r) => r.closest("label")!.textContent);
    expect(names.map((name) => name!.split("shop.")[0])).toEqual([
      "Checkout",
      "Sign in",
      "No steps yet",
    ]);
    expect(names[2]).toContain("No saved steps yet");
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByText("shop.example.test · Staging · Last run: Passed")).toBeTruthy();
    expect(
      screen.getByText("shop.example.test · Staging · Not run yet · Schedule paused"),
    ).toBeTruthy();
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Run" }).disabled).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: /Checkout/ }));
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByTestId("zof-run-result");
    expect(JSON.parse(fetchMock.mock.calls[1]![1].body)).toEqual({
      request: { kind: "routine", target: "web", routine_id: "jrn_a" },
    });
    expect(fetchMock.mock.calls[2]![0]).toBe("/v1/zof/runs/jrun_1?kind=routine");
  });

  it("keeps the list up when Zof refuses the pick, so the person can pick another", async () => {
    fetchMock
      .mockResolvedValueOnce(json(200, { truncated: false, routines: [row("jrn_a", "Ledger")] }))
      .mockResolvedValueOnce(
        json(200, {
          outcome: "refused",
          message: "That routine tests a desktop app, not a website. Pick another one.",
        }),
      );
    renderWithQueryClient(<ZofRunLauncher kind="routine" />);
    fireEvent.click(await screen.findByRole("radio", { name: /Ledger/ }));
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByText(/tests a desktop app/)).toBeTruthy();
    expect(screen.getByRole("radio", { name: /Ledger/ })).toBeTruthy();
  });

  it("takes a name when the list can't be read, or is cut short", async () => {
    fetchMock.mockResolvedValueOnce(json(503, {}));
    const first = renderWithQueryClient(<ZofRunLauncher kind="routine" />);
    expect(await screen.findByLabelText("Routine name")).toBeTruthy();
    first.unmount();
    fetchMock
      .mockResolvedValueOnce(json(200, { truncated: true, routines: [row("jrn_a", "Checkout")] }))
      .mockResolvedValueOnce(json(200, { outcome: "paused", message: "Zof didn’t answer." }));
    renderWithQueryClient(<ZofRunLauncher kind="routine" />);
    fireEvent.click(await screen.findByRole("radio", { name: /Checkout/ }));
    fireEvent.change(screen.getByLabelText("Not listed? Type its name"), {
      target: { value: "refunds" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByText("Zof didn’t answer.");
    expect(JSON.parse(fetchMock.mock.calls[2]![1].body)).toEqual({
      request: { kind: "routine", target: "web", name: "refunds" },
    });
  });

  it("says so when there is no website routine", async () => {
    fetchMock.mockResolvedValueOnce(
      json(200, { truncated: false, routines: [row("jrn_c", "Ledger", { target: "desktop" })] }),
    );
    renderWithQueryClient(<ZofRunLauncher kind="routine" />);
    expect(await screen.findByText("No website routines yet. Create one in Zof.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
  });

  it("still takes an app's name on the desktop card", () => {
    renderWithQueryClient(<ZofRunLauncher kind="desktop" />);
    expect(screen.getByLabelText("Desktop app")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("a run's result", () => {
  const show = (result: object) =>
    render(
      <ZofRoomRunCard
        roomId="room-1"
        run={{ kind: "result", runId: "jrun_1", result: readZofRunResult(result)! }}
      />,
    );

  it("reads status, sentence, steps, failed step, with the code behind Details", () => {
    show({
      state: "failed",
      status_word: "Failed",
      summary: "Your app no longer has what this step uses.",
      steps: { passed: 10, total: 19 },
      failures: ["Failed at step 11: Click"],
      more: "Record this step again.",
      code: "NOT_FOUND",
    });
    const card = screen.getByTestId("zof-run-result");
    expect(card.textContent).toBe(
      "FailedYour app no longer has what this step uses.10 of 19 steps passedFailed at step 11: ClickDetailsRecord this step again.Failure code: NOT_FOUND",
    );
    expect(screen.getByText("Failure code: NOT_FOUND").closest("details")!.open).toBe(false);
    expect(card.dataset.tone).toBe("failed");
  });

  it("uses Zof's own word for a run that never started: neither failed nor passed", () => {
    show({
      state: "unknown",
      status_word: "Stopped on our side",
      summary: "Zof couldn’t get a machine.",
      failures: [],
    });
    const card = screen.getByTestId("zof-run-result");
    expect(card.textContent).toBe("Stopped on our sideZof couldn’t get a machine.");
    expect(card.dataset.tone).toBe("unknown");
  });

  it("gives a pass a person helped with its own look", () => {
    show({ state: "unknown", status_word: "Passed with help", helped: true, summary: "x" });
    const card = screen.getByTestId("zof-run-result");
    expect(card.dataset.tone).toBe("helped");
    expect(card.textContent).toBe("Passed with helpx");
  });

  it("reads an older server's result, which has no word or steps", () => {
    show({ state: "failed", summary: "1 step failed.", failures: ["Pay"] });
    expect(screen.getByTestId("zof-run-result").textContent).toBe("Failed1 step failed.Pay");
  });
});

describe("a room's run card once the result is posted", () => {
  const run = {
    kind: "run",
    runId: "jrun_1",
    runKind: "routine",
    label: "Run Checkout",
    askedBy: "a@example.test",
    watchUrl: null,
    request: null,
  } as const;

  it("shows a member with no Zof link the posted result, without asking Zof", async () => {
    fetchMock.mockResolvedValue(
      json(200, { outcome: "link_zof_account", message: "Link your Zof account to run tests." }),
    );
    const { rerender } = render(<ZofRoomRunCard roomId="room-1" run={run} />);
    await screen.findByText("Link your Zof account to run tests.");
    fetchMock.mockClear();
    const posted = readZofRunResult({ state: "failed", summary: "It broke." })!;
    rerender(<ZofRoomRunCard roomId="room-1" run={run} posted={posted} />);
    expect(screen.getAllByTestId("zof-run-result")).toHaveLength(1);
    expect(screen.getByText("Run Checkout")).toBeTruthy();
    expect(screen.getByText("It broke.")).toBeTruthy();
    expect(screen.queryByTestId("live-view")).toBeNull();
    expect(screen.queryByText("Link your Zof account to run tests.")).toBeNull();
    cleanup();
    render(<ZofRoomRunCard roomId="room-1" run={run} posted={posted} />);
    expect(screen.getByText("It broke.")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("ZofRunWatch", () => {
  const announcement = () => screen.getByTestId("zof-run-announcement");
  const passed = (summary: string) =>
    readZofRunResult({ state: "passed", summary, steps: { passed: 9, total: 9 } })!;

  it("announces the result once, politely, in a region that was already there", async () => {
    fetchMock.mockResolvedValue(json(200, { state: "running", summary: "Running." }));
    const watch = (posted?: ReturnType<typeof passed>) => (
      <ZofRunWatch runId="jrun_1" runKind="routine" label="Run Checkout" posted={posted} />
    );
    const { rerender } = render(watch());
    const region = announcement();
    expect(region.getAttribute("role")).toBe("status");
    expect(region.textContent).toBe("");
    rerender(watch(passed("")));
    expect(announcement()).toBe(region);
    expect(region.textContent).toBe("Run Checkout: Passed. 9 of 9 steps passed.");
    rerender(watch(passed("Other words.")));
    expect(region.textContent).toBe("Run Checkout: Passed. 9 of 9 steps passed.");
  });

  it("doesn't announce a result that was already there when the room opened", () => {
    render(<ZofRunWatch runId="jrun_1" runKind="routine" label="Run" posted={passed("")} />);
    expect(announcement().textContent).toBe("");
  });

  it("drops the live view once it ends, says the result is coming, and asks for it at once", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { state: "running", summary: "Running." }));
    render(<ZofRunWatch runId="jrun_1" runKind="routine" label="Run Checkout" />);
    expect(screen.getByText("Running…")).toBeTruthy();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    fetchMock.mockResolvedValueOnce(json(200, { state: "running", summary: "Running." }));
    act(() => live.end());
    expect(screen.queryByTestId("live-view")).toBeNull();
    expect(screen.queryByText("Running…")).toBeNull();
    expect(screen.getByText("The run has ended. Getting the result…")).toBeTruthy();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });
});

describe("a plan to confirm", () => {
  const body = (value: string, confirmation: string) => ({
    outcome: "needs_confirmation",
    message: "Check the plan. Nothing starts until you press Start.",
    label: "Record Checkout",
    confirmation,
    plan: [
      { label: "Site", value: "shop.example.test" },
      { label: "What to do", value },
    ],
    plan_url: "https://console.example.test/routines/jrn_a",
  });
  const request = { kind: "routine", routine_id: "jrn_a" } as const;
  const show = (canAct: boolean) =>
    render(
      <ZofRunAnswerView
        answer={readZofRunAnswer(body("Buy one item.", "tok-1"))}
        request={request}
        sessionId="room-1"
        canAct={canAct}
      />,
    );

  it("starts only on Start, and shows a changed plan again", async () => {
    show(true);
    expect(screen.getByText("shop.example.test")).toBeTruthy();
    expect(screen.getByText("Buy one item.")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
    fetchMock.mockResolvedValueOnce(json(200, body("Buy two items.", "tok-2")));
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("Buy two items.")).toBeTruthy();
    fetchMock.mockResolvedValueOnce(
      json(200, { outcome: "started", message: "Started Record Checkout.", run_id: "jrun_1" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("Started Record Checkout.")).toBeTruthy();
    expect(fetchMock.mock.calls.map((c) => JSON.parse(c[1].body).request.confirmation)).toEqual([
      "tok-1",
      "tok-2",
    ]);
  });

  it("starts nothing on Cancel", () => {
    show(true);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByText("Cancelled. Nothing started.")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("never shows anyone else the plan", () => {
    show(false);
    expect(screen.queryByText("Buy one item.")).toBeNull();
    expect(screen.queryByText("Record Checkout")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("says when the plan is shortened, next to Start", () => {
    render(
      <ZofRunAnswerView
        answer={readZofRunAnswer({ ...body("Buy…", "tok-1"), plan_shortened: true })}
        request={request}
        canAct
      />,
    );
    expect(screen.getByText("Shortened here. Read the full plan in Zof first.")).toBeTruthy();
    expect(screen.getByRole("link", { name: /Open the full plan/ }).getAttribute("href")).toBe(
      "https://console.example.test/routines/jrn_a",
    );
  });

  it("goes back to the list on Cancel on the Tests page", async () => {
    fetchMock
      .mockResolvedValueOnce(json(200, { truncated: false, routines: [row("jrn_a", "Checkout")] }))
      .mockResolvedValueOnce(json(200, body("Buy one item.", "tok-1")));
    renderWithQueryClient(<ZofRunLauncher kind="routine" />);
    fireEvent.click(await screen.findByRole("radio", { name: /Checkout/ }));
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("radio", { name: /Checkout/ })).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  const room = (viewer: string, plan: "newest" | "older" | "started") => {
    viewerId.current = viewer;
    renderWithQueryClient(
      <ZofRoomRunCard
        roomId="room-1"
        plan={plan}
        run={{ kind: "plan", askedBy: "asker", request }}
      />,
    );
  };

  it("gets the asker a fresh plan in the room, asking only to see it", async () => {
    fetchMock.mockResolvedValueOnce(json(200, body("Buy one item.", "tok-1")));
    room("asker", "newest");
    expect(await screen.findByText("Buy one item.")).toBeTruthy();
    fetchMock.mockResolvedValueOnce(
      json(200, { outcome: "started", message: "Started it.", run_id: "jrun_1" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("Started it.")).toBeTruthy();
    expect(fetchMock.mock.calls.map((c) => JSON.parse(c[1].body))).toEqual([
      { request: { ...request, show_only: true }, session_id: "room-1" },
      { request: { ...request, confirmation: "tok-1" }, session_id: "room-1" },
    ]);
  });

  it("tells another member only that a plan is waiting, and asks Zof nothing", () => {
    room("other", "newest");
    expect(
      screen.getByText("A plan is waiting for the person who asked to confirm it."),
    ).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("reads an older waiting plan only when asked", async () => {
    room("asker", "older");
    expect(fetchMock).not.toHaveBeenCalled();
    fetchMock.mockResolvedValueOnce(json(200, body("Buy one item.", "tok-1")));
    fireEvent.click(screen.getByRole("button", { name: "Show the plan" }));
    expect(await screen.findByText("Buy one item.")).toBeTruthy();
  });

  it("only says Started once the room has that run", () => {
    room("asker", "started");
    expect(screen.getByText("The plan was started.")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("ZofRunAnswerView", () => {
  const choice = readZofRunAnswer({
    outcome: "needs_choice",
    message: "Which routine?",
    choice_field: "routine_id",
    choices: [{ value: "jrn_a", label: "Checkout" }],
  });

  it("lets the asker pick, and sends the pick in place of the words", async () => {
    fetchMock.mockResolvedValueOnce(
      json(200, { outcome: "refused", message: "Verify the site first." }),
    );
    render(
      <ZofRunAnswerView
        answer={choice}
        request={{ kind: "routine", name: "checkout" }}
        sessionId="room-1"
        canAct
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Checkout" }));
    await waitFor(() => expect(screen.getByText("Verify the site first.")).toBeTruthy());
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({
      request: { kind: "routine", routine_id: "jrn_a" },
      session_id: "room-1",
    });
  });

  it("leaves a room's picked card as a short Started: the room posts the run's own card", async () => {
    fetchMock.mockResolvedValueOnce(
      json(200, {
        outcome: "started",
        message: "Started Run Checkout.",
        run_id: "jrun_1",
        run_kind: "routine",
        label: "Run Checkout",
      }),
    );
    render(
      <ZofRunAnswerView answer={choice} request={{ kind: "routine" }} sessionId="room-1" canAct />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Checkout" }));
    expect(await screen.findByText("Started Run Checkout.")).toBeTruthy();
    expect(screen.queryByTestId("zof-run-watch")).toBeNull();
    expect(screen.queryByTestId("live-view")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("shows no pick and no approval to anyone else in the room", () => {
    const approval = readZofRunAnswer({
      outcome: "needs_approval",
      message: "Costs 5 credits.",
      missing: [
        {
          code: "needs_approval",
          detail: "Costs 5 credits.",
          fix_url: "https://console.example.test/routines/jrn_a",
        },
      ],
    });
    const { rerender } = render(
      <ZofRunAnswerView answer={choice} request={{ kind: "routine" }} canAct={false} />,
    );
    expect(screen.queryByRole("button", { name: "Checkout" })).toBeNull();
    rerender(
      <ZofRunAnswerView key="b" answer={approval} request={{ kind: "routine" }} canAct={false} />,
    );
    expect(screen.queryByRole("link", { name: /Approve in Zof/ })).toBeNull();
    rerender(<ZofRunAnswerView key="c" answer={approval} request={{ kind: "routine" }} canAct />);
    expect(screen.getByRole("link", { name: /Approve in Zof/ }).getAttribute("href")).toBe(
      "https://console.example.test/routines/jrn_a",
    );
  });
});
