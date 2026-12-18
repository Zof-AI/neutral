import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { Agent } from "@/hooks/useAgents";
import { authenticatedFetch } from "@/lib/identity";

export class SessionConnectorError extends Error {
  readonly status: number;
  constructor(status: number) {
    super(`Connector update failed with status ${status}`);
    this.status = status;
  }
}

/** Names of the registry connectors the session's agent has on. */
export function sessionConnectorIds(agent: Agent | undefined): string[] {
  return (agent?.mcp_servers ?? [])
    .filter((server) => server.transport === "registry")
    .map((server) => server.name);
}

/** Turns a registry connector on or off for one session, showing the change before the server confirms it. */
export function useToggleSessionConnector(sessionId: string) {
  const queryClient = useQueryClient();
  const queryKey = ["session-agent", sessionId];
  return useMutation({
    mutationFn: async ({ id, enabled }: { id: string; enabled: boolean }) => {
      const base = `/v1/sessions/${encodeURIComponent(sessionId)}/agent/mcp-servers`;
      const res = enabled
        ? await authenticatedFetch(base, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ name: id, transport: "registry" }),
          })
        : await authenticatedFetch(`${base}/${encodeURIComponent(id)}`, { method: "DELETE" });
      if (!res.ok) throw new SessionConnectorError(res.status);
    },
    onMutate: async ({ id, enabled }) => {
      await queryClient.cancelQueries({ queryKey });
      const previous = queryClient.getQueryData<Agent>(queryKey);
      queryClient.setQueryData<Agent>(queryKey, (agent) => {
        if (!agent) return agent;
        const others = (agent.mcp_servers ?? []).filter((server) => server.name !== id);
        return {
          ...agent,
          mcp_servers: enabled ? [...others, { name: id, transport: "registry" }] : others,
        };
      });
      return { previous };
    },
    onError: (_error, _variables, context) => {
      if (context?.previous) queryClient.setQueryData(queryKey, context.previous);
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey }),
  });
}

/** Plain-words message for a failed toggle. */
export function connectorErrorMessage(error: unknown, title: string, enabled: boolean): string {
  const action = `Couldn't turn ${enabled ? "on" : "off"} ${title}.`;
  if (error instanceof SessionConnectorError) {
    if (error.status === 401 || error.status === 403)
      return `${action} Only the session owner can change connectors.`;
    if (error.status === 404) return `${action} It's no longer available.`;
    if (error.status === 409) return `${action} It's already on.`;
    if (error.status === 400 || error.status === 422) return `${action} This session can't use it.`;
  }
  return `${action} Please try again.`;
}
