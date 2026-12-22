import { useState } from "react";
import { ChevronDownIcon, PlugIcon } from "lucide-react";
import { McpRegistryPicker } from "@/components/McpRegistry";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useSessionAgent } from "@/hooks/useAgents";
import { useMcpRegistryCatalog } from "@/hooks/useMcpRegistry";
import {
  connectorErrorMessage,
  sessionConnectorIds,
  useToggleSessionConnector,
} from "@/hooks/useSessionConnectors";
import { COMPOSER_COLLAPSED_LABEL_CLASS } from "./ChatComposer";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { cn } from "@/lib/utils";

/** Composer menu that turns workspace connectors on or off for the open session. */
export function ComposerConnectorsMenu(props: {
  sessionId: string;
  canEdit: boolean;
  /** True in a view-only session, where the chip only shows the count. */
  disabled?: boolean;
}) {
  const info = useServerInfo();
  if (info === "loading" || !info.enabled_connections?.includes("mcp")) return null;
  return <ConnectorsMenu {...props} />;
}

function ConnectorsMenu({
  sessionId,
  canEdit,
  disabled = false,
}: {
  sessionId: string;
  /** False for viewers; the server also refuses their changes. */
  canEdit: boolean;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [authorizing, setAuthorizing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<string[]>([]);
  const agent = useSessionAgent(sessionId);
  const catalog = useMcpRegistryCatalog(open);
  const toggle = useToggleSessionConnector(sessionId);
  const attached = sessionConnectorIds(agent.data);
  // The server decides ownership; an older server without the field falls back to the composer gate.
  const editable = canEdit && agent.data?.mcp_registry_editable !== false;
  // Custom servers share the name space, so a registry connector with the same name can't be added.
  const reservedNames = (agent.data?.mcp_servers ?? [])
    .filter((server) => server.transport !== "registry")
    .map((server) => server.name);
  const titleFor = (id: string) => catalog.services.find((s) => s.id === id)?.title ?? id;
  const onToggle = (id: string, enabled: boolean) => {
    setError(null);
    setPending((ids) => [...ids, id]);
    toggle.mutate(
      { id, enabled },
      {
        onError: (e) => setError(connectorErrorMessage(e, titleFor(id), enabled)),
        onSettled: () => setPending((ids) => ids.filter((pendingId) => pendingId !== id)),
      },
    );
  };
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        if (authorizing) return;
        if (next) {
          setError(null);
          if (agent.isError) void agent.refetch();
        }
        setOpen(next);
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={`Connectors: ${attached.length} on`}
          title="Connectors"
          data-testid="composer-connectors-chip"
          data-mobile-icon-button
          disabled={disabled}
          className="flex h-8 mobile-touch-target mobile-app:h-auto min-w-0 w-auto cursor-pointer items-center justify-center gap-1 rounded-lg bg-transparent px-2 text-foreground transition-colors hover:bg-muted/70 disabled:cursor-default disabled:text-muted-foreground disabled:hover:bg-transparent dark:hover:bg-muted/50 md:h-7"
        >
          <PlugIcon className="size-3 shrink-0" />
          <span
            className={cn("min-w-0 truncate text-ui font-normal", COMPOSER_COLLAPSED_LABEL_CLASS)}
          >
            {attached.length ? `Connectors · ${attached.length}` : "Connectors"}
          </span>
          <ChevronDownIcon className="size-4 shrink-0 opacity-60" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        collisionPadding={12}
        data-testid="composer-connectors-menu"
        className="flex max-h-[var(--radix-popover-content-available-height)] w-72 max-w-[calc(100vw-2rem)] flex-col gap-0 p-0"
      >
        <div className="shrink-0 border-b border-border px-3 py-2.5">
          <h3 className="text-sm font-medium">Connectors</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {editable
              ? "Changes apply from the agents' next reply, including agents you add later."
              : "Only the session owner can change connectors."}
          </p>
        </div>
        {agent.isError && (
          <p role="alert" className="px-3 pt-2 text-xs text-destructive">
            Couldn't load this session's connectors. Close and reopen to try again.
          </p>
        )}
        {error && (
          <p role="alert" className="px-3 pt-2 text-xs text-destructive">
            {error}
          </p>
        )}
        <McpRegistryPicker
          attached={attached}
          catalog={catalog}
          reservedNames={reservedNames}
          busy={!editable || !agent.data}
          busyIds={pending}
          onToggle={onToggle}
          onAuthorizingChange={setAuthorizing}
          manageLabel="Manage connectors"
          switchSize="sm"
        />
      </PopoverContent>
    </Popover>
  );
}
