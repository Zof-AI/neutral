import { useId } from "react";
import { CheckIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { IntegrationLogo } from "./IntegrationLogo";
import type { IntegrationItem } from "./integrationsModel";

const OPEN_CLASS = cn(
  "flex h-full w-full items-start gap-3 rounded-xl border border-border bg-card p-3 text-left transition-colors",
  "hover:bg-muted/50 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none",
  "aria-[current=true]:border-ring",
);

function Connected() {
  return (
    <span className="flex items-center gap-1 text-xs text-muted-foreground">
      <CheckIcon aria-hidden className="size-3.5 text-success" />
      Connected
    </span>
  );
}

/**
 * One app in the grid. The card is the button that opens its details; Connect sits beside it,
 * not inside it, so each is its own control.
 */
export function AppCard({
  item,
  selected,
  connecting,
  canConnect,
  isAdmin,
  error,
  onOpen,
  onConnect,
  onSetUp,
}: {
  item: IntegrationItem;
  selected: boolean;
  connecting: boolean;
  /** Whether this viewer can start a Connect here; members can't add an app. */
  canConnect: boolean;
  isAdmin: boolean;
  /** Why this app's last Connect failed. */
  error: string | null;
  onOpen: () => void;
  onConnect: () => void;
  onSetUp: () => void;
}) {
  const descriptionId = useId();
  const reconnect = item.status === "reconnect";
  const setUp = item.needsSetup && isAdmin;
  const waiting = item.needsSetup && !isAdmin && item.status !== "connected";
  const needsConnect = item.status === "not_connected" || item.status === "not_added";
  return (
    <li data-settings-region-row className="relative min-w-0">
      <button
        type="button"
        data-settings-row-action="open"
        data-integration-key={item.key}
        aria-label={item.title}
        aria-describedby={descriptionId}
        aria-current={selected ? "true" : undefined}
        className={cn(OPEN_CLASS, "flex-col")}
        onClick={onOpen}
      >
        <IntegrationLogo templateId={item.logoId} title={item.title} />
        <span className="w-full min-w-0 space-y-0.5">
          <span className="block truncate text-sm font-medium">{item.title}</span>
          <span id={descriptionId} className="line-clamp-2 block text-xs text-muted-foreground">
            {item.description}
          </span>
          {reconnect && (
            <span className="block text-xs font-medium text-destructive">Reconnect needed</span>
          )}
          {waiting && (
            <span className="block text-xs font-medium">
              Your admin needs to set up {item.title} first
            </span>
          )}
          {error && (
            <span role="alert" className="block text-xs text-destructive">
              {error}
            </span>
          )}
        </span>
      </button>
      <div className="absolute top-3 right-3">
        {item.status === "connected" && <Connected />}
        {reconnect && (
          <Button
            size="xs"
            variant="outline"
            data-settings-row-action="reconnect"
            aria-describedby={descriptionId}
            disabled={connecting}
            onClick={onConnect}
          >
            Reconnect
          </Button>
        )}
        {needsConnect && setUp && (
          <Button
            size="xs"
            variant="outline"
            data-settings-row-action="setUp"
            aria-describedby={descriptionId}
            onClick={onSetUp}
          >
            Set up
          </Button>
        )}
        {needsConnect && !setUp && canConnect && (
          <Button
            size="xs"
            variant="outline"
            data-settings-row-action="connect"
            aria-describedby={descriptionId}
            disabled={connecting || waiting}
            onClick={onConnect}
          >
            Connect
          </Button>
        )}
      </div>
    </li>
  );
}

/** One MCP server in the Active list: a row that opens its details. */
export function ServerRow({
  item,
  selected,
  onOpen,
}: {
  item: IntegrationItem;
  selected: boolean;
  onOpen: () => void;
}) {
  const descriptionId = useId();
  return (
    <li data-settings-region-row className="min-w-0">
      <button
        type="button"
        data-settings-row-action="open"
        data-integration-key={item.key}
        aria-label={item.title}
        aria-describedby={descriptionId}
        aria-current={selected ? "true" : undefined}
        className={cn(OPEN_CLASS, "items-center")}
        onClick={onOpen}
      >
        <IntegrationLogo templateId={item.logoId} title={item.title} />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium">{item.title}</span>
          <span id={descriptionId} className="block truncate text-xs text-muted-foreground">
            {item.description}
          </span>
        </span>
        {item.status === "connected" && <Connected />}
        {item.status === "reconnect" && (
          <span className="shrink-0 text-xs font-medium text-destructive">Reconnect needed</span>
        )}
      </button>
    </li>
  );
}
