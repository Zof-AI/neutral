import { vi } from "vitest";
import type { ConnectorTemplate, ConnectorView } from "@/lib/connectorsApi";

type Handler = (init: RequestInit | undefined) => Response | Promise<Response>;

export function json(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

/** Answers `authenticatedFetch` by "METHOD /path"; anything unrouted is a 404 the test sees. */
export function fakeServer(routes: Record<string, Handler | Response>) {
  const calls: { key: string; body: unknown }[] = [];
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).split("?")[0];
    const key = `${init?.method ?? "GET"} ${path}`;
    calls.push({ key, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const route = routes[key];
    if (!route) return json({ reason: "unrouted", message: `No test route for ${key}` }, 404);
    return typeof route === "function" ? route(init) : route.clone();
  });
  return { fetcher, calls };
}

export const tracker: ConnectorView = {
  id: "tracker",
  title: "Work tracker",
  url: "https://mcp.example.com/mcp",
  kind: "mcp",
  source: "custom",
  sign_in: "oauth",
  template_id: null,
  template_version: null,
  shared_account: false,
  health: {
    status: "error",
    last_ok_at: 1_765_000_000,
    last_error_kind: "upstream_timeout",
    tools_refreshed_at: 1_765_000_000,
    tools_stale: false,
  },
  tools: [
    {
      name: "read_ticket",
      risk: "read",
      needs_review: false,
      workspace_rule: "allow",
      my_rule: null,
      effective_rule: "allow",
      reason: "Workspace rule: allow",
    },
    {
      name: "close_ticket",
      risk: "write",
      needs_review: true,
      workspace_rule: "ask",
      my_rule: null,
      effective_rule: "ask",
      reason: "Workspace rule: ask",
    },
  ],
  url_query_set: true,
};

export const notesTemplate: ConnectorTemplate = {
  id: "notes",
  version: 1,
  title: "Notes",
  description: "Read and write team notes.",
  vendor: "Example Vendor",
  docs_url: "https://docs.example.com/mcp",
  sign_in: "oauth",
  verified: "probe",
  tools: [{ name: "search", risk: "read", default_rule: "allow" }],
};
