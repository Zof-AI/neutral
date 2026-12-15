import { describe, expect, it, vi } from "vitest";
import {
  computeFileDiff,
  createFileDiffComputer,
  FILE_DIFF_WORKER_STARTUP_MS,
  type FileDiffWorkerRequest,
  type FileDiffWorkerResponse,
} from "./fileDiffComputation";

const request = (before: string | null, after: string | null, ignoreWhitespace = false) => ({
  path: "src/app.ts",
  before,
  after,
  ignoreWhitespace,
  revision: "r1",
});

describe("computeFileDiff", () => {
  it("diffs added, deleted, and modified files with full contents", () => {
    expect(computeFileDiff(request(null, "a\nb\n")).type).toBe("new");
    expect(computeFileDiff(request("a\n", null)).type).toBe("deleted");
    const modified = computeFileDiff(request("a\nb\n", "a\nB\n"));
    expect(modified.type).toBe("change");
    expect(modified.isPartial).toBe(false);
    expect(modified.additionLines).toEqual(["a\n", "B\n"]);
    expect(modified.lang).toBe("typescript");
  });

  it("keys the renderer's caches by the text, not only the revision it was given", () => {
    const key = (before: string | null, after: string | null) =>
      computeFileDiff(request(before, after)).cacheKey;
    // The same revision with different text, as two sessions deleting a same-named file give.
    expect(key("const one = 1;\n", null)).not.toBe(key("const two = 2;\n", null));
    expect(key("a\n", "b\n")).not.toBe(key("a\n", "c\n"));
    expect(key("a\n", "b\n")).not.toBe(key("x\n", "b\n"));
    // The same text keeps its key, so a review reopened on it reuses what was drawn.
    expect(key("a\n", "b\n")).toBe(key("a\n", "b\n"));
    expect(key("a\n", "b\n")).toMatch(/^r1:before:/);
  });

  it("drops leading and trailing whitespace changes when asked, like Monaco", () => {
    expect(computeFileDiff(request("  a\nb \n", "a\nb\n")).hunks).not.toHaveLength(0);
    expect(computeFileDiff(request("  a\nb \n", "a\nb\n", true)).hunks).toHaveLength(0);
  });

  it("diffs a million-line file", () => {
    const after = Array.from({ length: 1_000_000 }, (_, line) => `export const value${line} = 1;`)
      .join("\n")
      .concat("\n");
    const fileDiff = computeFileDiff(request(null, after));
    expect(fileDiff.additionLines).toHaveLength(1_000_000);
    expect(fileDiff.unifiedLineCount).toBeGreaterThanOrEqual(1_000_000);
    // Seconds on a fast machine, several times that under coverage.
  }, 60_000);
});

class FakeWorker {
  onmessage: ((event: MessageEvent<FileDiffWorkerResponse>) => void) | null = null;
  onerror: (() => void) | null = null;
  terminate = vi.fn();
  posted: FileDiffWorkerRequest[] = [];
  postMessage(message: FileDiffWorkerRequest) {
    this.posted.push(message);
  }
  reply(response: FileDiffWorkerResponse) {
    this.onmessage?.({ data: response } as MessageEvent<FileDiffWorkerResponse>);
  }
}

describe("createFileDiffComputer", () => {
  it("computes in place without workers", async () => {
    const computer = createFileDiffComputer(null);
    await expect(computer.compute(request("a\n", "b\n"))).resolves.toMatchObject({
      type: "change",
    });
  });

  it("matches worker replies to their requests", async () => {
    const worker = new FakeWorker();
    const computer = createFileDiffComputer(() => worker as unknown as Worker);
    const first = computer.compute(request("a\n", "b\n"));
    const second = computer.compute(request("c\n", "d\n"));
    const [one, two] = worker.posted;
    worker.reply({ id: two!.id, error: "too big" });
    worker.reply({ id: one!.id, fileDiff: computeFileDiff(one!.request) });
    await expect(first).resolves.toMatchObject({ type: "change" });
    await expect(second).rejects.toThrow("too big");
  });

  /** Workers the test holds; each start can be made to throw. */
  function workerPool(throws = () => false) {
    const workers: FakeWorker[] = [];
    const computer = createFileDiffComputer(() => {
      if (throws()) throw new Error("Worker blocked");
      const worker = new FakeWorker();
      workers.push(worker);
      return worker as unknown as Worker;
    });
    return { workers, computer };
  }

  it("diffs on the page when a worker can't be made, and uses a later one that runs", async () => {
    let blocked = true;
    const { workers, computer } = workerPool(() => blocked);
    await expect(computer.compute(request("a\n", "b\n"))).resolves.toMatchObject({
      type: "change",
    });
    blocked = false;
    // The next file doesn't wait for the worker tried behind it.
    await expect(computer.compute(request("a\n", "b\n"))).resolves.toMatchObject({
      type: "change",
    });
    expect(workers[0]!.posted).toHaveLength(0);
    workers[0]!.reply({ started: true });
    const onWorker = computer.compute(request("c\n", "d\n"));
    const [sent] = workers[0]!.posted;
    workers[0]!.reply({ id: sent!.id, fileDiff: computeFileDiff(sent!.request) });
    await expect(onWorker).resolves.toMatchObject({ type: "change" });
  });

  it("diffs on the page when the worker fails to load or crashes", async () => {
    const { workers, computer } = workerPool();
    const pending = [
      computer.compute(request("a\n", "b\n")),
      computer.compute(request("c\n", "d\n")),
    ];
    workers[0]!.onerror?.();
    const diffs = await Promise.all(pending);
    expect(diffs.map((diff) => diff.additionLines)).toEqual([["b\n"], ["d\n"]]);
    expect(workers[0]!.terminate).toHaveBeenCalled();
  });

  it("diffs on the page when the worker never answers, and stops trying after three", async () => {
    vi.useFakeTimers();
    try {
      const { workers, computer } = workerPool();
      for (let round = 0; round < 5; round += 1) {
        const diff = computer.compute(request("a\n", "b\n"));
        await vi.advanceTimersByTimeAsync(FILE_DIFF_WORKER_STARTUP_MS);
        await expect(diff).resolves.toMatchObject({ type: "change" });
      }
      expect(workers).toHaveLength(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("leaves a long diff to a worker that runs", async () => {
    vi.useFakeTimers();
    try {
      const { workers, computer } = workerPool();
      const done = vi.fn();
      void computer.compute(request("a\n", "b\n")).then(done);
      workers[0]!.reply({ started: true });
      await vi.advanceTimersByTimeAsync(FILE_DIFF_WORKER_STARTUP_MS * 5);
      expect(done).not.toHaveBeenCalled();
      const [sent] = workers[0]!.posted;
      workers[0]!.reply({ id: sent!.id, fileDiff: computeFileDiff(sent!.request) });
      await vi.advanceTimersByTimeAsync(0);
      expect(done).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it("fails a file the page can't diff either", async () => {
    const { computer } = workerPool(() => true);
    const broken = { ...request("a\n", "b\n"), after: 7 as unknown as string };
    await expect(computer.compute(broken)).rejects.toThrow();
  });

  it("lets go of waiting files when the review closes", async () => {
    const { workers, computer } = workerPool();
    const pending = computer.compute(request("a\n", "b\n"));
    computer.dispose();
    await expect(pending).rejects.toThrow("closed");
    expect(workers[0]!.terminate).toHaveBeenCalled();
  });
});
