import { afterEach, expect, it, vi } from "vitest";
import { BOOT_PROBE_TIMEOUT_MS } from "./bootCapabilities";
import { startAfterTracing } from "./startAfterTracing";

const tracing = vi.hoisted(() => ({ finishLoading: () => {}, init: vi.fn() }));

// Apart from the other tests: a mocked module loads once per file, and this load stalls.
vi.mock("./telemetry", async () => {
  await new Promise<void>((resolve) => {
    tracing.finishLoading = resolve;
  });
  return { initBrowserTelemetry: tracing.init };
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

it("starts once when the tracing load stalls, and leaves a late load unused", async () => {
  vi.useFakeTimers();
  vi.stubEnv("VITE_OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318");
  const start = vi.fn();

  startAfterTracing(start);
  await vi.advanceTimersByTimeAsync(BOOT_PROBE_TIMEOUT_MS - 1);
  expect(start).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1);
  await vi.runAllTimersAsync();
  expect(start).toHaveBeenCalledTimes(1);

  tracing.finishLoading();
  await vi.dynamicImportSettled();
  await vi.runAllTimersAsync();
  expect(tracing.init).not.toHaveBeenCalled();
  expect(start).toHaveBeenCalledTimes(1);
});
