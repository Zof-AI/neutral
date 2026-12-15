import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type * as ConnectorsApiModule from "./connectorsApi";
import { authorizeRegistryService, type RegistryService } from "./mcpRegistry";
import { ConnectorsApiError, startConnectorSignIn } from "./connectorsApi";

vi.mock("./connectorsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ConnectorsApiModule>()),
  startConnectorSignIn: vi.fn(),
}));

const service: RegistryService = {
  id: "tracker",
  title: "Tracker",
  description: "",
  auth: "oauth",
  connected: false,
  tools: [],
  connect_provider: "mcp-tracker",
};
let popup: {
  closed: boolean;
  opener: unknown;
  location: { href: string };
  close: ReturnType<typeof vi.fn>;
};
beforeEach(() => {
  vi.useFakeTimers();
  popup = { closed: false, opener: window, location: { href: "about:blank" }, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  delete window.__ZOF_NEUTRAL_BASE_PATH__;
});

it("waits for the server callback, honors a base path, and isolates the opener", async () => {
  window.__ZOF_NEUTRAL_BASE_PATH__ = "/zof-neutral";
  const result = authorizeRegistryService(service, new AbortController().signal);
  expect(popup.opener).toBeNull();
  expect(popup.location.href).toContain(
    "/zof-neutral/v1/connections/mcp-tracker/connect?return_to=%2Fzof-neutral%2Fsettings%2Fintegrations",
  );
  popup.location.href = "https://provider.example/authorize?mcp-tracker=connected";
  await vi.advanceTimersByTimeAsync(500);
  expect(popup.close).not.toHaveBeenCalled();
  popup.location.href = `${window.location.origin}/zof-neutral/settings/integrations?mcp-tracker=connected`;
  await vi.advanceTimersByTimeAsync(500);
  await expect(result).resolves.toBeUndefined();
  expect(popup.close).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});

it("reports the server's OAuth rejection", async () => {
  const result = authorizeRegistryService(service, new AbortController().signal);
  const assertion = expect(result).rejects.toThrow("Sign-in failed");
  popup.location.href = `${window.location.origin}/settings/integrations?mcp-tracker=error`;
  await vi.advanceTimersByTimeAsync(500);
  await assertion;
});

it("handles a closed or blocked popup without enabling a service", async () => {
  const result = authorizeRegistryService(service, new AbortController().signal);
  const assertion = expect(result).rejects.toThrow("Sign-in cancelled");
  popup.closed = true;
  await vi.advanceTimersByTimeAsync(500);
  await assertion;
  vi.mocked(window.open).mockReturnValue(null);
  await expect(authorizeRegistryService(service, new AbortController().signal)).rejects.toThrow(
    "Allow pop-ups",
  );
});

it("closes the popup and cancels polling when the picker unmounts", async () => {
  const controller = new AbortController();
  const result = authorizeRegistryService(service, controller.signal);
  const assertion = expect(result).rejects.toThrow("Sign-in cancelled");
  controller.abort();
  await assertion;
  expect(popup.close).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});

it("closes the popup and clears timers when authorization times out", async () => {
  const result = authorizeRegistryService(service, new AbortController().signal);
  const assertion = expect(result).rejects.toThrow("Sign-in timed out");
  await vi.advanceTimersByTimeAsync(299_999);
  expect(popup.close).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1);
  await assertion;
  expect(popup.close).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});

it("requires a Databricks workspace and includes it in the existing provider flow", async () => {
  const databricks = { ...service, auth: "databricks" as const, connect_provider: "databricks" };
  const controller = new AbortController();
  await expect(authorizeRegistryService(databricks, controller.signal)).rejects.toThrow(
    "workspace URL",
  );
  expect(window.open).not.toHaveBeenCalled();
  const result = authorizeRegistryService(
    databricks,
    controller.signal,
    "https://workspace.example.test",
  );
  const url = new URL(popup.location.href, window.location.origin);
  expect(url.pathname).toBe("/v1/connections/databricks/connect");
  expect(url.searchParams.get("workspace")).toBe("https://workspace.example.test");
  const assertion = expect(result).rejects.toThrow("cancelled");
  controller.abort();
  await assertion;
});

it("signs in to a workspace connector through its own connect route", async () => {
  const connector: RegistryService = { ...service, id: "notes", connect_provider: "oauth" };
  vi.mocked(startConnectorSignIn).mockResolvedValue("https://auth.example.com/authorize?x=1");
  const result = authorizeRegistryService(connector, new AbortController().signal);
  await vi.advanceTimersByTimeAsync(0);
  expect(startConnectorSignIn).toHaveBeenCalledWith(
    "notes",
    "/settings/integrations?tab=apps&popup=1",
  );
  expect(popup.location.href).toBe("https://auth.example.com/authorize?x=1");
  expect(popup.location.href).not.toContain("/v1/connections/oauth/connect");
  popup.location.href = `${window.location.origin}/settings/integrations?connector=notes&connector_oauth=connected`;
  await vi.advanceTimersByTimeAsync(500);
  await expect(result).resolves.toBeUndefined();
});

it("closes the popup and shows the server's reason when a connector sign-in cannot start", async () => {
  const connector: RegistryService = { ...service, id: "notes", connect_provider: "oauth" };
  vi.mocked(startConnectorSignIn).mockRejectedValue(
    new ConnectorsApiError(409, "oauth_client_required", "An admin must set an OAuth app first."),
  );
  await expect(authorizeRegistryService(connector, new AbortController().signal)).rejects.toThrow(
    "An admin must set an OAuth app first.",
  );
  expect(popup.close).toHaveBeenCalledOnce();
});

it("reports a connector callback error", async () => {
  const connector: RegistryService = { ...service, id: "notes", connect_provider: "oauth" };
  vi.mocked(startConnectorSignIn).mockResolvedValue("https://auth.example.com/authorize");
  const result = authorizeRegistryService(connector, new AbortController().signal);
  const assertion = expect(result).rejects.toThrow("Sign-in failed");
  await vi.advanceTimersByTimeAsync(0);
  popup.location.href = `${window.location.origin}/settings/integrations?connector=notes&connector_oauth=error&reason=sign_in_expired`;
  await vi.advanceTimersByTimeAsync(500);
  await assertion;
});
