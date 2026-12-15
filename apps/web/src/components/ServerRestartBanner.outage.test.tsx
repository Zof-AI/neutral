// Guards the outage banner driven by the live updates connection: a plain outage
// must show without waiting for HTTP reads to fail, short blips must not flash it,
// and recovery must clear it.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type * as BannerApi from "./ServerRestartBanner";

let ServerRestartBanner: typeof BannerApi.ServerRestartBanner;
let OUTAGE_DEBOUNCE_MS: number;
let RECONNECTED_NOTICE_MS: number;

const OFFLINE = "Can't reach the server. Reconnecting…";

beforeEach(async () => {
  vi.resetModules();
  await act(async () => {
    ({ ServerRestartBanner, OUTAGE_DEBOUNCE_MS, RECONNECTED_NOTICE_MS } =
      await import("./ServerRestartBanner"));
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

/** A stand-in for the updates socket's connection state. */
function fakeConnection(initiallyConnected = true) {
  let connected = initiallyConnected;
  const listeners = new Set<() => void>();
  return {
    isConnected: () => connected,
    subscribeStatus(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    set(value: boolean) {
      connected = value;
      for (const listener of listeners) listener();
    },
  };
}

/** Stub fetch so /health answers per `server.up`, and count the probes. */
function stubServer() {
  const server = { up: false, probes: 0 };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    if (String(input).includes("/health")) server.probes += 1;
    if (!server.up) throw new TypeError("Failed to fetch");
    return new Response("ok");
  });
  return server;
}

function renderBanner(connection: ReturnType<typeof fakeConnection>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ServerRestartBanner connection={connection} />
    </QueryClientProvider>,
  );
}

it("waits a couple of seconds before saying anything", () => {
  expect(OUTAGE_DEBOUNCE_MS).toBeGreaterThanOrEqual(2_000);
  expect(OUTAGE_DEBOUNCE_MS).toBeLessThanOrEqual(3_000);
});

it("does not flash for a blip shorter than the debounce", async () => {
  vi.useFakeTimers();
  const server = stubServer();
  const connection = fakeConnection();
  renderBanner(connection);

  act(() => connection.set(false));
  await act(() => vi.advanceTimersByTimeAsync(OUTAGE_DEBOUNCE_MS - 500));
  act(() => connection.set(true));
  await act(() => vi.advanceTimersByTimeAsync(10_000));

  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(server.probes).toBe(0);
});

it("shows a plain outage with no failed reads, once the server stops answering", async () => {
  vi.useFakeTimers();
  stubServer();
  const connection = fakeConnection();
  renderBanner(connection);

  act(() => connection.set(false));
  await act(() => vi.advanceTimersByTimeAsync(OUTAGE_DEBOUNCE_MS - 1));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(100));

  expect(screen.getByRole("status")).toHaveTextContent(OFFLINE);
  expect(screen.getByRole("button", { name: "Retry now" })).toBeVisible();
});

it("stays quiet when the stream drops but the server still answers", async () => {
  vi.useFakeTimers();
  const server = stubServer();
  server.up = true;
  const connection = fakeConnection();
  renderBanner(connection);

  act(() => connection.set(false));
  await act(() => vi.advanceTimersByTimeAsync(OUTAGE_DEBOUNCE_MS + 1_000));

  expect(server.probes).toBe(1);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("Retry now checks at once, then says Reconnected and clears", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  const server = stubServer();
  const connection = fakeConnection();
  renderBanner(connection);
  act(() => connection.set(false));
  await act(() => vi.advanceTimersByTimeAsync(OUTAGE_DEBOUNCE_MS + 100));
  expect(screen.getByRole("status")).toHaveTextContent(OFFLINE);

  server.up = true;
  const before = server.probes;
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Retry now" }));
    await vi.advanceTimersByTimeAsync(10);
  });

  expect(server.probes).toBe(before + 1);
  expect(screen.getByRole("status")).toHaveTextContent("Reconnected");
  expect(screen.queryByRole("button", { name: "Retry now" })).not.toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(RECONNECTED_NOTICE_MS + 10));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("clears when the stream reconnects on its own", async () => {
  vi.useFakeTimers();
  stubServer();
  const connection = fakeConnection();
  renderBanner(connection);
  act(() => connection.set(false));
  await act(() => vi.advanceTimersByTimeAsync(OUTAGE_DEBOUNCE_MS + 100));
  expect(screen.getByRole("status")).toHaveTextContent(OFFLINE);

  act(() => connection.set(true));
  expect(screen.getByRole("status")).toHaveTextContent("Reconnected");
  await act(() => vi.advanceTimersByTimeAsync(RECONNECTED_NOTICE_MS + 10));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("keeps retrying in the background until the server is back", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  const server = stubServer();
  const connection = fakeConnection();
  renderBanner(connection);
  act(() => connection.set(false));
  await act(() => vi.advanceTimersByTimeAsync(OUTAGE_DEBOUNCE_MS + 100));
  const afterShow = server.probes;

  await act(() => vi.advanceTimersByTimeAsync(30_000));
  expect(server.probes).toBeGreaterThan(afterShow);
  expect(screen.getByRole("status")).toHaveTextContent(OFFLINE);

  server.up = true;
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(screen.queryByText(OFFLINE)).not.toBeInTheDocument();
});

it("ignores a stream that was never connected", async () => {
  vi.useFakeTimers();
  const server = stubServer();
  const connection = fakeConnection(false);
  renderBanner(connection);
  await act(() => vi.advanceTimersByTimeAsync(10_000));
  expect(server.probes).toBe(0);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("starts the failed-reads count over after a recovery", async () => {
  vi.useFakeTimers();
  stubServer();
  const connection = fakeConnection();
  renderBanner(connection);
  const { notifyServerAnswer } = await import("@/lib/serverRestart");
  act(() => {
    for (let i = 0; i < 3; i += 1) notifyServerAnswer(true);
  });
  expect(screen.getByRole("status")).toHaveTextContent(OFFLINE);

  act(() => connection.set(false));
  act(() => connection.set(true));
  await act(() => vi.advanceTimersByTimeAsync(RECONNECTED_NOTICE_MS + 10));
  act(() => notifyServerAnswer(true));

  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("leaves the page under the notice clickable, and keeps the button out of the announcement", async () => {
  vi.useFakeTimers();
  stubServer();
  const connection = fakeConnection();
  renderBanner(connection);
  act(() => connection.set(false));
  await act(() => vi.advanceTimersByTimeAsync(OUTAGE_DEBOUNCE_MS + 100));

  const status = screen.getByRole("status");
  const retry = screen.getByRole("button", { name: "Retry now" });
  expect(status).not.toContainElement(retry);
  expect(status.closest(".pointer-events-none")).not.toBeNull();
  expect(retry).toHaveClass("pointer-events-auto");
});
