import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const fetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/identity")>()),
  authenticatedFetch: fetchMock,
}));
vi.mock("./ZofLiveView", () => ({ ZofLiveView: () => <div data-testid="live-view" /> }));

const { ZofRunAnswerView, ZofRunLauncher } = await import("./ZofRun");
const { readZofRunAnswer } = await import("@/lib/zofRuns");

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => {
  cleanup();
  fetchMock.mockReset();
});

describe("ZofRunLauncher", () => {
  it("starts a free run as the person and shows it live, then its result", async () => {
    fetchMock
      .mockResolvedValueOnce(json(200, { outcome: "started", message: "Started.", run_id: "jrun_1", run_kind: "routine", label: "Run Checkout" }))
      .mockResolvedValueOnce(json(200, { state: "failed", summary: "1 step failed.", failures: ["Pay button"], report_url: "https://console.example.test/r" }));
    render(<ZofRunLauncher kind="routine" />);
    fireEvent.change(screen.getByLabelText("Routine"), { target: { value: "checkout" } });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(screen.getByTestId("zof-run-result")).toBeTruthy());
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({ request: { kind: "routine", name: "checkout" } });
    expect(fetchMock.mock.calls[1]![0]).toBe("/v1/zof/runs/jrun_1?kind=routine");
    expect(screen.getByText("Pay button")).toBeTruthy();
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
    fetchMock.mockResolvedValueOnce(json(200, { outcome: "refused", message: "Verify the site first." }));
    render(<ZofRunAnswerView answer={choice} request={{ kind: "routine", name: "checkout" }} sessionId="room-1" canAct />);
    fireEvent.click(screen.getByRole("button", { name: "Checkout" }));
    await waitFor(() => expect(screen.getByText("Verify the site first.")).toBeTruthy());
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({ request: { kind: "routine", routine_id: "jrn_a" }, session_id: "room-1" });
  });

  it("shows no pick and no approval to anyone else in the room", () => {
    const approval = readZofRunAnswer({
      outcome: "needs_approval",
      message: "Costs 5 credits.",
      missing: [{ code: "needs_approval", detail: "Costs 5 credits.", fix_url: "https://console.example.test/routines/jrn_a" }],
    });
    const { rerender } = render(<ZofRunAnswerView answer={choice} request={{ kind: "routine" }} canAct={false} />);
    expect(screen.queryByRole("button", { name: "Checkout" })).toBeNull();
    rerender(<ZofRunAnswerView key="b" answer={approval} request={{ kind: "routine" }} canAct={false} />);
    expect(screen.queryByRole("link", { name: /Approve in Zof/ })).toBeNull();
    rerender(<ZofRunAnswerView key="c" answer={approval} request={{ kind: "routine" }} canAct />);
    expect(screen.getByRole("link", { name: /Approve in Zof/ }).getAttribute("href")).toBe("https://console.example.test/routines/jrn_a");
  });
});
