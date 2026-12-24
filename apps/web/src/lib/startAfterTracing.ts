import { withBootTimeout } from "./bootCapabilities";

/**
 * Run `start` with browser tracing in place when a collector was configured at build time.
 * Everyone else starts at once, and never downloads the tracing packages.
 */
export function startAfterTracing(start: () => void): void {
  if (!import.meta.env.VITE_OTEL_EXPORTER_OTLP_ENDPOINT?.trim()) {
    start();
    return;
  }
  let started = false;
  const tracing = import("./telemetry")
    .then(({ initBrowserTelemetry }) => {
      // Too late to trace from the first request, so leave the running app's requests alone.
      if (!started) initBrowserTelemetry();
    })
    // Tracing is optional: the app still opens when it can't load.
    .catch((error: unknown) => console.warn("Browser tracing could not start", error));
  void withBootTimeout(tracing, undefined).then(() => {
    started = true;
    // Its own task: an error thrown here would be a rejection, which the opening screen misses.
    setTimeout(start, 0);
  });
}
