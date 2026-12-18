import { useEffect, useState } from "react";
import { IntegrationLogo } from "@/components/integrations/IntegrationLogo";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useMcpRegistryCatalog, useRegistrySignIn } from "@/hooks/useMcpRegistry";
import { Link } from "@/lib/routing";
import { isElectronShell } from "@/lib/nativeBridge";
import { withBasePath } from "@/lib/basePath";
import { integrationsPath } from "@/lib/integrationsPaths";
import type { RegistryService } from "@/lib/mcpRegistry";
import { cn } from "@/lib/utils";

const manageClass =
  "shrink-0 border-t border-border px-3 py-2.5 text-xs text-muted-foreground hover:text-foreground hover:underline";

export function McpRegistryPicker({
  attached,
  reservedNames,
  onToggle,
  busy,
  onAuthorizingChange,
  catalog,
  manageLabel = "Manage MCP accounts",
  switchSize,
  busyIds,
}: {
  attached: string[];
  reservedNames?: string[];
  onToggle: (id: string, enabled: boolean) => void;
  busy: boolean;
  onAuthorizingChange?: (pending: boolean) => void;
  catalog?: ReturnType<typeof useMcpRegistryCatalog>;
  manageLabel?: string;
  switchSize?: "sm" | "default";
  /** Rows with a change in flight; other rows stay usable. */
  busyIds?: string[];
}) {
  const ownCatalog = useMcpRegistryCatalog(!catalog);
  const { services, error, loading, refresh } = catalog ?? ownCatalog;
  const { signIn, authorizing, error: connectionError, clearError } = useRegistrySignIn(refresh);
  const [workspaceService, setWorkspaceService] = useState<string | null>(null);
  const [workspace, setWorkspace] = useState("");
  useEffect(() => {
    onAuthorizingChange?.(authorizing !== null);
  }, [authorizing, onAuthorizingChange]);
  useEffect(() => () => onAuthorizingChange?.(false), [onAuthorizingChange]);

  async function enable(service: RegistryService, workspaceUrl?: string) {
    clearError();
    if (service.connected) {
      onToggle(service.id, true);
      return;
    }
    if (service.auth === "databricks" && !workspaceUrl) {
      setWorkspaceService(service.id);
      return;
    }
    if (!(await signIn(service, workspaceUrl))) return;
    setWorkspaceService(null);
    if (!attached.includes(service.id)) onToggle(service.id, true);
  }

  const unavailable = attached.filter((id) => !services.some((s) => s.id === id));
  return (
    <div className="flex min-h-0 flex-col">
      {error && (
        <div className="px-3 py-2 text-xs">
          <p role="alert" className="text-destructive">
            {error}
          </p>
          <Button size="sm" variant="link" onClick={() => void refresh()}>
            Retry
          </Button>
        </div>
      )}
      {loading && <p className="px-3 py-2 text-xs text-muted-foreground">Loading MCP services…</p>}
      {!loading && !error && !services.length && (
        <p className="px-3 py-2 text-xs text-muted-foreground">
          No managed services are available for your account.
        </p>
      )}
      <ul className="min-h-0 overflow-y-auto py-1 empty:hidden">
        {services.map((service) => {
          const selected = attached.includes(service.id);
          const tokenNeeded = service.auth === "bearer" && !service.connected;
          const conflict = reservedNames?.includes(service.id);
          return (
            <li key={service.id} className="px-3 py-1.5">
              <label className="flex items-center gap-3" title={service.description}>
                <span className="flex min-w-0 flex-1 items-center gap-2">
                  <IntegrationLogo
                    templateId={service.template_id}
                    title={service.title}
                    size="sm"
                  />
                  <span className="min-w-0">
                    <span className="block truncate text-sm text-foreground">{service.title}</span>
                    <span
                      className={cn(
                        "block text-xs",
                        selected && !service.connected && authorizing !== service.id && !conflict
                          ? "text-amber-600 dark:text-amber-500"
                          : "text-muted-foreground",
                      )}
                    >
                      {conflict
                        ? "A custom server already uses this name"
                        : authorizing === service.id
                          ? "Authorizing…"
                          : service.connected
                            ? "Connected"
                            : tokenNeeded
                              ? "Connect your account in settings"
                              : "Needs sign-in"}
                    </span>
                  </span>
                </span>
                <Switch
                  aria-label={service.title}
                  size={switchSize}
                  checked={selected}
                  disabled={
                    busy ||
                    busyIds?.includes(service.id) ||
                    authorizing !== null ||
                    conflict ||
                    (tokenNeeded && !selected)
                  }
                  onCheckedChange={(next) =>
                    next ? void enable(service) : onToggle(service.id, false)
                  }
                />
              </label>
              {selected && !service.connected && !tokenNeeded && (
                <Button
                  size="sm"
                  variant="link"
                  disabled={busy || authorizing !== null}
                  onClick={() => void enable(service)}
                >
                  Reconnect
                </Button>
              )}
              {workspaceService === service.id && (
                <div className="mt-3 space-y-2">
                  <Input
                    aria-label="Databricks workspace URL"
                    placeholder="https://your-workspace.cloud.databricks.com"
                    value={workspace}
                    onChange={(e) => setWorkspace(e.target.value)}
                    disabled={busy || authorizing !== null}
                  />
                  <Button
                    size="sm"
                    disabled={busy || authorizing !== null || !workspace.trim()}
                    onClick={() => void enable(service, workspace.trim())}
                  >
                    Connect workspace
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={authorizing !== null}
                    onClick={() => setWorkspaceService(null)}
                  >
                    Cancel
                  </Button>
                </div>
              )}
              {connectionError?.id === service.id && (
                <p role="alert" className="mt-2 text-sm text-destructive">
                  {connectionError.message}
                </p>
              )}
            </li>
          );
        })}
        {!loading &&
          unavailable.map((id) => (
            <li key={id} className="px-3 py-1.5">
              <label className="flex items-center justify-between gap-3 text-sm">
                <span className="min-w-0">
                  <span className="block truncate">{id}</span>
                  <span className="block text-xs text-muted-foreground">
                    {error ? "Could not load service" : "No longer available"} · turn off to remove
                  </span>
                </span>
                <Switch
                  aria-label={id}
                  checked
                  disabled={busy || authorizing !== null}
                  onCheckedChange={() => onToggle(id, false)}
                />
              </label>
            </li>
          ))}
      </ul>
      {isElectronShell() ? (
        <Link className={manageClass} to={integrationsPath("apps")}>
          {manageLabel}
        </Link>
      ) : (
        <a
          className={manageClass}
          href={withBasePath(integrationsPath("apps"))}
          target="_blank"
          rel="noopener noreferrer"
        >
          {manageLabel}
        </a>
      )}
    </div>
  );
}
