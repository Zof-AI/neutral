/** Accepts the default "<user>'s arca" host name, or the id saved by the cloud workspace option. */

import type { Host } from "@/hooks/useHosts";

export const ARCA_HOST_ID_STORAGE_KEY = "zof-neutral:arca-host-id";

export function isArcaHost(
  host: Pick<Host, "host_id" | "name">,
  storedArcaHostId: string | null,
): boolean {
  return (
    host.name.endsWith("'s arca") ||
    (storedArcaHostId !== null && host.host_id === storedArcaHostId)
  );
}

/** Prefer the remembered cloud workspace, then one with the default name and a live connection. */
export function findConnectedArcaHost(
  hosts: readonly Host[],
  storedArcaHostId: string | null,
): Host | undefined {
  const connectedHosts = hosts.filter((host) => host.status === "online" && !host.sandbox_provider);
  return (
    connectedHosts.find((host) => host.host_id === storedArcaHostId) ??
    connectedHosts.find((host) => isArcaHost(host, storedArcaHostId))
  );
}

/** The host id last connected via the cloud workspace option, or null. */
export function readArcaHostId(): string | null {
  try {
    return localStorage.getItem(ARCA_HOST_ID_STORAGE_KEY);
  } catch {
    return null;
  }
}

/** Remember (or with null, forget) the cloud workspace host id. */
export function writeArcaHostId(hostId: string | null): void {
  try {
    if (hostId === null) localStorage.removeItem(ARCA_HOST_ID_STORAGE_KEY);
    else localStorage.setItem(ARCA_HOST_ID_STORAGE_KEY, hostId);
  } catch {
    // Storage unavailable (private mode) — the cloud workspace option simply stays
    // offered; reconnecting an already-connected host is harmless.
  }
}
