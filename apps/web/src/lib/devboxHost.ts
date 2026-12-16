/** Accepts the default per-user host name, or the id saved by the cloud workspace option. */

import type { Host } from "@/hooks/useHosts";

export const DEVBOX_HOST_ID_STORAGE_KEY = "zof-neutral:arca-host-id";

export function isDevboxHost(
  host: Pick<Host, "host_id" | "name">,
  storedDevboxHostId: string | null,
): boolean {
  return (
    host.name.endsWith("'s arca") ||
    (storedDevboxHostId !== null && host.host_id === storedDevboxHostId)
  );
}

/** Prefer the remembered cloud workspace, then one with the default name and a live connection. */
export function findConnectedDevboxHost(
  hosts: readonly Host[],
  storedDevboxHostId: string | null,
): Host | undefined {
  const connectedHosts = hosts.filter((host) => host.status === "online" && !host.sandbox_provider);
  return (
    connectedHosts.find((host) => host.host_id === storedDevboxHostId) ??
    connectedHosts.find((host) => isDevboxHost(host, storedDevboxHostId))
  );
}

/** The host id last connected via the cloud workspace option, or null. */
export function readDevboxHostId(): string | null {
  try {
    return localStorage.getItem(DEVBOX_HOST_ID_STORAGE_KEY);
  } catch {
    return null;
  }
}

/** Remember (or with null, forget) the cloud workspace host id. */
export function writeDevboxHostId(hostId: string | null): void {
  try {
    if (hostId === null) localStorage.removeItem(DEVBOX_HOST_ID_STORAGE_KEY);
    else localStorage.setItem(DEVBOX_HOST_ID_STORAGE_KEY, hostId);
  } catch {
    // Storage unavailable (private mode) — the cloud workspace option simply stays
    // offered; reconnecting an already-connected host is harmless.
  }
}
