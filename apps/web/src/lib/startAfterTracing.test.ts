import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const tracing = vi.hoisted(() => ({ loads: 0, init: vi.fn() }));

vi.mock("./telemetry", () => {
  tracing.loads += 1;
  return { initBrowserTelemetry: tracing.init };
});

beforeEach(() => {
  vi.resetModules();
  tracing.loads = 0;
  tracing.init.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe("startAfterTracing", () => {
  it("starts at once and never loads tracing when no collector is configured", async () => {
    vi.stubEnv("VITE_OTEL_EXPORTER_OTLP_ENDPOINT", " ");
    const { startAfterTracing } = await import("./startAfterTracing");
    const start = vi.fn();

    startAfterTracing(start);

    expect(start).toHaveBeenCalledTimes(1);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(tracing.loads).toBe(0);
  });

  it("starts only once tracing is in place when a collector is configured", async () => {
    vi.stubEnv("VITE_OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318");
    const { startAfterTracing } = await import("./startAfterTracing");
    const start = vi.fn();

    startAfterTracing(start);

    expect(start).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(start).toHaveBeenCalledTimes(1));
    expect(tracing.init).toHaveBeenCalledTimes(1);
    expect(tracing.init.mock.invocationCallOrder[0]).toBeLessThan(
      start.mock.invocationCallOrder[0]!,
    );
  });

  it("still starts the app when tracing fails", async () => {
    vi.stubEnv("VITE_OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    tracing.init.mockImplementation(() => {
      throw new Error("tracing failed");
    });
    const { startAfterTracing } = await import("./startAfterTracing");
    const start = vi.fn();

    startAfterTracing(start);

    await vi.waitFor(() => expect(start).toHaveBeenCalledTimes(1));
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("lets an error from the app itself surface as an uncaught error", async () => {
    vi.useFakeTimers();
    vi.stubEnv("VITE_OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { startAfterTracing } = await import("./startAfterTracing");

    startAfterTracing(() => {
      throw new Error("app failed");
    });
    await vi.dynamicImportSettled();

    // Thrown out of the timer, which a browser reports as an "error" event.
    expect(() => vi.runAllTimers()).toThrow("app failed");
    expect(warn).not.toHaveBeenCalled();
  });
});
