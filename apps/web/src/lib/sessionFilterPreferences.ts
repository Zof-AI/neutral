// Device-local owner and archived preferences seed the sidebar on mount.

const STORAGE_KEY = "zof-neutral:session-filter";

/**
 * Which slice of sessions the sidebar shows. Mirrors the sidebar's tab
 * vocabulary; kept here so validation and the stored format live together.
 */
export type SessionFilter = "all" | "mine" | "shared" | "archived";
/** Owner selection is independent of whether archived sessions are shown. */
export type SidebarOwnerFilter = Exclude<SessionFilter, "archived"> | "none";
// One default for new viewers; changing it leaves saved owner choices intact.
export const DEFAULT_SIDEBAR_OWNER = "mine" as const satisfies SidebarOwnerFilter;

/** Where other people use the server, a new viewer also sees what they share. */
export function defaultSidebarOwner(othersUseServer: boolean): "all" | "mine" {
  return othersUseServer ? "all" : DEFAULT_SIDEBAR_OWNER;
}

export const DEFAULT_SESSION_FILTER: SessionFilter = DEFAULT_SIDEBAR_OWNER;

const SESSION_FILTERS = new Set<string>(["all", "mine", "shared", "archived"]);

/**
 * Read the persisted session filter. Returns {@link DEFAULT_SESSION_FILTER}
 * when nothing is stored, on a server render (no `window`), when storage is
 * inaccessible, or when the stored value isn't a filter this build knows —
 * never throws, so a corrupt or stale entry can't strand the viewer on a slice
 * the menu can't show.
 *
 * `multiUser` mirrors the sidebar's backend sharing configuration. When sharing
 * is unavailable, a saved "shared" value falls back to the default rather than
 * scoping the list to a slice with no menu entry to leave it by.
 */
export function readSessionFilter(multiUser: boolean): SessionFilter {
  if (typeof window === "undefined") return DEFAULT_SESSION_FILTER;
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(STORAGE_KEY);
  } catch {
    return DEFAULT_SESSION_FILTER;
  }
  if (raw === null || !SESSION_FILTERS.has(raw)) return DEFAULT_SESSION_FILTER;
  if (raw === "shared" && !multiUser) return DEFAULT_SESSION_FILTER;
  return raw as SessionFilter;
}

/**
 * Persist the session filter. Swallows quota/access errors so a failed write
 * can't break the sidebar.
 */
export function writeSessionFilter(value: SessionFilter): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(STORAGE_KEY, value);
  } catch {
    // The filter is a local view preference; losing it is harmless.
  }
}

const OWNER_STORAGE_KEY = "zof-neutral:sidebar-owner";

/** The owners a viewer chose to see; null while they haven't, so the default can wait for the server. */
export function readSidebarOwnerFilter(multiUser: boolean): SidebarOwnerFilter | null {
  try {
    const value = window.localStorage.getItem(OWNER_STORAGE_KEY);
    if (["all", "mine", "shared", "none"].includes(value ?? ""))
      return value === "shared" && !multiUser
        ? DEFAULT_SIDEBAR_OWNER
        : (value as SidebarOwnerFilter);
    if (window.localStorage.getItem(STORAGE_KEY) === null) return null;
  } catch {
    return null;
  }
  const previous = readSessionFilter(multiUser);
  // The former Archived view included accessible sessions from every owner.
  return previous === "archived" ? "all" : previous;
}

export function writeSidebarOwnerFilter(value: SidebarOwnerFilter): void {
  try {
    window.localStorage.setItem(OWNER_STORAGE_KEY, value);
  } catch {
    /* Local preference only. */
  }
}
