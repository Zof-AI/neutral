import { describe, expect, it } from "vitest";
import {
  readZofRoutines,
  readZofRunAnswer,
  readZofRunResult,
  safeLink,
  withChoice,
  zofRoomRunItem,
} from "./zofRuns";

describe("zofRuns", () => {
  it("reads a started answer and never invents a run", () => {
    const started = readZofRunAnswer({
      outcome: "started",
      message: "Started.",
      run_id: "jrun_1",
      run_kind: "routine",
    });
    expect(started).toMatchObject({ outcome: "started", runId: "jrun_1", runKind: "routine" });
    expect(readZofRunAnswer({ outcome: "started", message: "Started." }).outcome).toBe("paused");
    expect(readZofRunAnswer({ outcome: "started", message: "x", run_id: "a/b" }).outcome).toBe(
      "paused",
    );
    expect(readZofRunAnswer({ outcome: "passed", message: "x" }).outcome).toBe("paused");
    expect(readZofRunAnswer(null).outcome).toBe("paused");
  });

  it("keeps choices only for a field it may set, and drops unsafe links", () => {
    const choice = readZofRunAnswer({
      outcome: "needs_choice",
      message: "Which?",
      choice_field: "routine_id",
      choices: [{ value: "jrn_a", label: "Checkout" }, { label: "no value" }],
      missing: [{ code: "x", detail: "Fix", fix_url: "javascript:alert(1)" }],
    });
    expect(choice.choices).toEqual([{ value: "jrn_a", label: "Checkout", description: null }]);
    expect(choice.missing[0]!.fixUrl).toBeNull();
    expect(
      readZofRunAnswer({
        outcome: "needs_choice",
        message: "?",
        choice_field: "company",
        choices: [{ value: "x" }],
      }).choices,
    ).toEqual([]);
    expect(safeLink("https://console.example.test/a")).toBe("https://console.example.test/a");
    expect(safeLink("http://evil.example.test")).toBeNull();
  });

  it("reads a plan to confirm only when it is whole", () => {
    const plan = {
      outcome: "needs_confirmation",
      message: "Check the plan.",
      confirmation: "tok",
      plan: [{ label: "Site", value: "shop.example.test" }],
    };
    expect(readZofRunAnswer(plan)).toMatchObject({ confirmation: "tok", plan: plan.plan });
    expect(readZofRunAnswer({ ...plan, plan: [] }).outcome).toBe("paused");
    expect(readZofRunAnswer({ ...plan, plan: [{ label: "Site" }] }).outcome).toBe("paused");
    expect(readZofRunAnswer({ ...plan, confirmation: undefined }).outcome).toBe("paused");
  });

  it("reads a room's waiting plan, and what its run answers", () => {
    const asked = { kind: "routine", name: "checkout" };
    const item = (resource_type: string, resource: object) => ({
      type: "resource_event",
      event_type: "zof.test_run",
      resource_type,
      resource_id: "jrun_1",
      resource: { asked_by: "a", request: asked, ...resource },
    });
    const waiting = { outcome: "needs_confirmation", message: "A plan is waiting." };
    expect(zofRoomRunItem(item("zof_test_request", waiting))).toEqual({
      kind: "plan",
      askedBy: "a",
      request: asked,
    });
    expect(zofRoomRunItem(item("zof_test_run", { run_id: "jrun_1" }))).toMatchObject({
      kind: "run",
      request: asked,
    });
  });

  it("a picked routine id replaces the words", () => {
    expect(withChoice({ kind: "routine", name: "checkout" }, "routine_id", "jrn_a")).toEqual({
      kind: "routine",
      routine_id: "jrn_a",
    });
    expect(withChoice({ kind: "routine" }, "company_id", "x")).toEqual({ kind: "routine" });
  });

  it("reads only server run items", () => {
    const base = { type: "resource_event", event_type: "zof.test_run" };
    expect(
      zofRoomRunItem({
        ...base,
        resource_type: "zof_test_run",
        resource_id: "jrun_1",
        resource: { run_id: "jrun_1", asked_by: "a@example.test" },
      }),
    ).toMatchObject({ kind: "run", runId: "jrun_1", askedBy: "a@example.test" });
    expect(
      zofRoomRunItem({
        ...base,
        event_type: "zof.test_run.reference",
        resource_type: "zof_test_run",
        resource_id: "jrun_1",
        resource: { run_id: "jrun_1" },
      }),
    ).toBeNull();
    expect(
      zofRoomRunItem({
        ...base,
        resource_type: "zof_test_run",
        resource_id: "other",
        resource: { run_id: "jrun_1" },
      }),
    ).toBeNull();
    expect(
      zofRoomRunItem({
        ...base,
        resource_type: "zof_test_result",
        resource_id: "jrun_1",
        resource: { run_id: "jrun_1", state: "passed", summary: "ok" },
      }),
    ).toMatchObject({ kind: "result" });
    expect(readZofRunResult({ state: "done" })).toBeNull();
  });

  it("reads routines, and calls one web or desktop only when the server does", () => {
    const row = { routine_id: "jrn_a", name: "Checkout", site: "shop.example.test", can_run: true };
    const list = readZofRoutines({
      routines: [row, { ...row, target: "desktop" }, { name: "No id" }],
      truncated: true,
    });
    expect(list?.truncated).toBe(true);
    expect(list?.routines.map((r) => r.target)).toEqual([null, "desktop"]);
    expect(list?.routines[0]).toMatchObject({ canRun: true, paused: false, lastResult: null });
    expect(readZofRoutines({ outcome: "paused", message: "x" })).toBeNull();
  });
});
