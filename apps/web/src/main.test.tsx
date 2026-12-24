import { afterEach, beforeEach, expect, it, vi } from "vitest";

const boot = vi.hoisted(() => ({ order: [] as string[], finishLoading: () => {} }));

vi.mock("./App.tsx", () => ({ default: () => null }));
vi.mock("react-dom/client", () => ({
  createRoot: () => ({ render: () => boot.order.push("render") }),
}));
vi.mock("./lib/telemetry", async () => {
  boot.order.push("tracing requested");
  // Held open, so a request that doesn't wait for tracing shows up before it.
  await new Promise<void>((resolve) => {
    boot.finishLoading = resolve;
  });
  return { initBrowserTelemetry: () => boot.order.push("tracing ready") };
});

beforeEach(() => {
  vi.resetModules();
  boot.order.length = 0;
  document.body.innerHTML = '<div id="root"></div>';
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      boot.order.push("request");
      return Response.json({});
    }),
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

// First, because the mocked module is only ever loaded once.
it("starts without tracing when no collector is configured", async () => {
  vi.stubEnv("VITE_OTEL_EXPORTER_OTLP_ENDPOINT", "");

  await import("./main");

  expect(boot.order).toContain("render");
  await vi.waitFor(() => expect(boot.order).toContain("request"));
  expect(boot.order).not.toContain("tracing requested");
  expect(boot.order).not.toContain("tracing ready");
}, 60_000);

it("sends no request until configured tracing is ready", async () => {
  vi.stubEnv("VITE_OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318");

  await import("./main");
  await vi.waitFor(() => expect(boot.order).toContain("tracing requested"));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(boot.order).toEqual(["tracing requested"]);

  boot.finishLoading();
  await vi.waitFor(() => expect(boot.order).toContain("render"));
  expect(boot.order.slice(0, 2)).toEqual(["tracing requested", "tracing ready"]);
  await vi.waitFor(() => expect(boot.order).toContain("request"));
}, 60_000);
