import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";

/** A server-wide default policy returned by the admin CRUD API. */
export interface DefaultPolicy {
  id: string | null;
  object: "default_policy";
  /** Config-file policies have ``source: "config"`` and are read-only. */
  source?: "config";
  name: string;
  type: string;
  handler: string;
  factory_params?: Record<string, unknown> | null;
  enabled: boolean;
  created_at: number | null;
  updated_at: number | null;
  created_by: string | null;
}

// ── Query helpers ────────────────────────────────────────────────────────────

export const DEFAULT_POLICIES_QUERY_KEY = ["default-policies"];

/**
 * Thrown when the server forbids listing global policies (HTTP 403). A backend
 * may restrict the surface to an allowlist, so the caller can distinguish "not
 * permitted" from a transient error and hide the section instead of erroring.
 */
export class PoliciesForbiddenError extends Error {}

interface DefaultPolicyList {
  data: DefaultPolicy[];
  /** What a policy on commands can't do for the agents in use here. */
  policy_notice?: string | null;
}

async function fetchDefaultPolicies(): Promise<DefaultPolicyList> {
  const res = await authenticatedFetch("/v1/policies");
  if (res.status === 403) {
    throw new PoliciesForbiddenError("Not permitted to list default policies");
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return (await res.json()) as DefaultPolicyList;
}

// ── Hooks ────────────────────────────────────────────────────────────────────

const defaultPoliciesQuery = {
  queryKey: DEFAULT_POLICIES_QUERY_KEY,
  queryFn: fetchDefaultPolicies,
  staleTime: 5_000,
};

/** Fetch all server-wide default policies. */
export function useDefaultPolicies(enabled = true) {
  return useQuery({ ...defaultPoliciesQuery, enabled, select: (list) => list.data });
}

/** What a new policy on commands can't do for the agents in use on this server. */
export function useDefaultPolicyNotice(enabled: boolean) {
  return useQuery({
    ...defaultPoliciesQuery,
    enabled,
    select: (list) => list.policy_notice ?? null,
  });
}

/** POST /v1/policies — create a new default policy. */
export function useAddDefaultPolicy() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload: {
      name: string;
      type: "python" | "url";
      handler: string;
      factory_params?: Record<string, unknown> | null;
    }) => {
      const res = await authenticatedFetch("/v1/policies", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      return (await res.json()) as DefaultPolicy;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: DEFAULT_POLICIES_QUERY_KEY });
    },
  });
}

/** PATCH /v1/policies/{id} — toggle enabled state. */
export function useUpdateDefaultPolicy() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ policyId, enabled }: { policyId: string; enabled: boolean }) => {
      const res = await authenticatedFetch(`/v1/policies/${encodeURIComponent(policyId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      return (await res.json()) as DefaultPolicy;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: DEFAULT_POLICIES_QUERY_KEY });
    },
  });
}

/** DELETE /v1/policies/{id} — remove a default policy. */
export function useDeleteDefaultPolicy() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (policyId: string) => {
      const res = await authenticatedFetch(`/v1/policies/${encodeURIComponent(policyId)}`, {
        method: "DELETE",
      });
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: DEFAULT_POLICIES_QUERY_KEY });
    },
  });
}
