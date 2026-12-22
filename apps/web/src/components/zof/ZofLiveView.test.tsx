import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { widthBucket, type ZofLiveDeps, ZofLiveSession, zofLiveUrls } from "@/lib/zofLiveView";
import { ZofLiveView } from "./ZofLiveView";

const JPEG = new Uint8Array([0xff, 0xd8, 0xff, 0xe0]);
const LEASE = { renewEveryS: 5, fps: 2, viewport: { width: 1280, height: 800 } };

const json = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });

function deps(frame: () => Response, lease: () => Response = () => json(200, LEASE)) {
  const calls: Array<{ url: string; method: string }> = [];
  const revoked: string[] = [];
  let n = 0;
  const value: ZofLiveDeps = {
    fetch: async (url, init) => {
      const method = init.method ?? "GET";
      calls.push({ url, method });
      if (method === "PUT") return lease();
      if (method === "DELETE") return new Response(null, { status: 204 });
      return frame();
    },
    createUrl: () => `blob:frame-${++n}`,
    revokeUrl: (url) => revoked.push(url),
    width: () => 900,
  };
  return { value, calls, revoked };
}

afterEach(() => cleanup());

describe("zofLiveView helpers", () => {
  it("puts the room on the query and rounds widths up to a bucket", () => {
    expect(zofLiveUrls("run_1", "room 1")).toEqual({
      lease: "/v1/zof/runs/run_1/live?session_id=room%201",
      frame: "/v1/zof/runs/run_1/live/frame?session_id=room%201",
    });
    expect(widthBucket(900)).toBe(960);
    expect(widthBucket(5000)).toBe(1280);
    expect(widthBucket(0)).toBeNull();
  });
});

describe("ZofLiveSession backoff", () => {
  it("waits longer after each pause in a row, up to 30 s", async () => {
    vi.useFakeTimers();
    try {
      const at: number[] = [];
      const d = deps(
        () => json(503, {}),
        () => {
          at.push(Date.now());
          return json(503, { error: "live_paused", message: "x" }, { "retry-after": "2" });
        },
      );
      const session = new ZofLiveSession("run_1", null, () => undefined, d.value);
      session.start();
      await vi.advanceTimersByTimeAsync(120_000);
      session.stop();
      const gaps = at.slice(1).map((t, i) => t - at[i]!);
      expect(gaps.slice(0, 5)).toEqual([2_000, 4_000, 8_000, 16_000, 30_000]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("ZofLiveView", () => {
  it("leases, then shows the frame, and says view only", async () => {
    const d = deps(
      () =>
        new Response(JPEG, { status: 200, headers: { "content-type": "image/jpeg", etag: '"1"' } }),
    );
    render(<ZofLiveView runId="run_1" deps={d.value} />);
    const img = await screen.findByAltText("The test’s screen, live");
    expect(img.getAttribute("src")).toBe("blob:frame-1");
    expect(screen.getByText("Watching")).toBeTruthy();
    expect(screen.getByText("View only.")).toBeTruthy();
    expect(d.calls[0]).toEqual({ url: "/v1/zof/runs/run_1/live", method: "PUT" });
  });

  it("asks an unlinked person to link their Zof account, and stops asking", async () => {
    const d = deps(
      () => json(403, {}),
      () => json(403, { error: "link_zof_account", message: "x" }),
    );
    render(<ZofLiveView runId="run_1" deps={d.value} />);
    expect(
      (await screen.findAllByText("Link your Zof account to watch this run.")).length,
    ).toBeGreaterThan(0);
    expect(d.calls.filter((c) => c.method === "GET")).toEqual([]);
  });

  it("says why a lapsed member can't watch and what to do, and stops asking", async () => {
    const words = "Your company requires two-step sign-in. Turn it on in Zof, then try again.";
    const d = deps(
      () => json(403, {}),
      () => json(403, { error: "forbidden", message: words, reason: "two_factor_required" }),
    );
    render(<ZofLiveView runId="run_1" deps={d.value} />);
    expect((await screen.findAllByText(words)).length).toBeGreaterThan(0);
    expect(d.calls.filter((c) => c.method === "GET")).toEqual([]);
  });

  it("keeps its own words for a refusal without a reason", async () => {
    const d = deps(
      () => json(403, {}),
      () => json(403, { error: "forbidden", message: "console words" }),
    );
    render(<ZofLiveView runId="run_1" deps={d.value} />);
    expect((await screen.findAllByText("You can’t watch this run.")).length).toBeGreaterThan(0);
    expect(screen.queryByText("console words")).toBeNull();
  });

  it("never keeps an older frame up while a secret is on screen", async () => {
    let first = true;
    const d = deps(() => {
      if (first) {
        first = false;
        return new Response(JPEG, {
          status: 200,
          headers: { "content-type": "image/jpeg", etag: '"1"' },
        });
      }
      return json(503, { error: "live_hidden", message: "x" }, { "retry-after": "60" });
    });
    render(<ZofLiveView runId="run_1" deps={d.value} />);
    await screen.findByAltText("The test’s screen, live");
    await waitFor(() => expect(screen.queryByAltText("The test’s screen, live")).toBeNull(), {
      timeout: 3000,
    });
    expect(screen.getAllByText("Hidden while a secret is on screen.").length).toBeGreaterThan(0);
    expect(d.revoked).toContain("blob:frame-1");
  });

  it("shows the paused words when the server can't be reached, never a blank panel", async () => {
    const d = deps(
      () => json(503, {}),
      () => json(503, { error: "live_paused", message: "x" }, { "retry-after": "60" }),
    );
    render(<ZofLiveView runId="run_1" deps={d.value} />);
    expect((await screen.findAllByText("Paused, retrying.")).length).toBeGreaterThan(0);
  });

  it("tells a view-only room member the view is off, and stops asking", async () => {
    const d = deps(
      () => json(403, {}),
      () => json(403, { error: "view_only", message: "x" }),
    );
    render(<ZofLiveView runId="run_1" sessionId="room-1" deps={d.value} />);
    expect(
      (await screen.findAllByText("You can only view this room, so its live view is off for you."))
        .length,
    ).toBeGreaterThan(0);
    expect(d.calls.filter((c) => c.method === "GET")).toEqual([]);
    expect(d.calls[0]!.url).toBe("/v1/zof/runs/run_1/live?session_id=room-1");
  });

  it("tells its owner when the run has ended", async () => {
    const onEnded = vi.fn();
    const d = deps(() => json(410, { error: "session_ended", message: "x" }));
    render(<ZofLiveView runId="run_1" deps={d.value} onEnded={onEnded} />);
    await waitFor(() => expect(onEnded).toHaveBeenCalledTimes(1));
  });

  it("ends the lease when it unmounts", async () => {
    const d = deps(
      () =>
        new Response(JPEG, { status: 200, headers: { "content-type": "image/jpeg", etag: '"1"' } }),
    );
    const view = render(<ZofLiveView runId="run_1" deps={d.value} />);
    await screen.findByAltText("The test’s screen, live");
    view.unmount();
    expect(d.calls.some((c) => c.method === "DELETE")).toBe(true);
  });
});
