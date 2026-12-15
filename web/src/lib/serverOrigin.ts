/**
 * Helpers for classifying the server URL that serves standalone web.
 *
 * A loopback-only server's links open on this computer alone, so Share says so, and
 * is off where such a server has no accounts to add.
 */

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"]);

export function isLocalServerOrigin(origin: string): boolean {
  try {
    const { hostname } = new URL(origin);
    return LOOPBACK_HOSTS.has(hostname);
  } catch {
    return false;
  }
}

export function isCurrentServerLocal(): boolean {
  if (typeof window === "undefined") return false;
  return isLocalServerOrigin(window.location.origin);
}
