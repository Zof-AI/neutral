/**
 * Run `start` with browser tracing in place when a collector was configured at build time.
 * Everyone else starts at once, and never downloads the tracing packages.
 */
export function startAfterTracing(start: () => void): void {
  if (!import.meta.env.VITE_OTEL_EXPORTER_OTLP_ENDPOINT?.trim()) {
    start();
    return;
  }
  void import("./telemetry")
    .then(({ initBrowserTelemetry }) => initBrowserTelemetry())
    // Tracing is optional: the app still opens when it can't load.
    .catch((error: unknown) => console.warn("Browser tracing could not start", error))
    .then(start);
}
