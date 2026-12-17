import { MonitorCloudIcon, MonitorIcon } from "lucide-react";

import type { Host } from "@/hooks/useHosts";
import { cn } from "@/lib/utils";

/**
 * Compact host row for a `<Select>` item — icon, name, and an
 * online/offline status.
 *
 * Its own module rather than a sibling dialog's export: the dialogs that
 * render host pickers also reference each other (``ResumeWithDirectoryDialog``
 * takes ``buildReconnectCommand`` from ``ReconnectSessionDialog``, which
 * offers ``SwitchHostDialog``), so hanging the shared label off any one of
 * them closes an import cycle.
 *
 * @param host - The host to render, e.g. ``{name: "mac-laptop", status:
 *   "online"}``.
 */
export function HostLabel({ host }: { host: Host }) {
  return (
    <span className="flex items-center gap-2">
      {host.name.toLowerCase().includes("cloud") ? (
        <MonitorCloudIcon className="size-4 text-muted-foreground" />
      ) : (
        <MonitorIcon className="size-4 text-muted-foreground" />
      )}
      <span className="text-ui">{host.name}</span>
      <HostStatus status={host.status} />
    </span>
  );
}

const HOST_STATUS_LABEL: Record<Host["status"], string> = {
  online: "Online",
  offline: "Offline",
};

/** Status beside a host name; sized like the picker's secondary text so it reads as meta, not a shout. */
export function HostStatus({ status }: { status: Host["status"] }) {
  const isOnline = status === "online";
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 text-xs",
        isOnline ? "text-success" : "text-muted-foreground",
      )}
    >
      <span
        aria-hidden
        className={cn(
          "inline-block size-1.5 rounded-full",
          isOnline ? "bg-success" : "bg-muted-foreground",
        )}
      />
      {HOST_STATUS_LABEL[status]}
    </span>
  );
}
