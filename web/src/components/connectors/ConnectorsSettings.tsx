import { useCallback, useEffect, useRef, useState } from "react";
import { PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { useMcpRegistryCatalog } from "@/hooks/useMcpRegistry";
import {
  ConnectorsApiError,
  isUnreadable,
  listConnectors,
  listTemplates,
  type ConnectorEntry,
  type ConnectorTemplate,
} from "@/lib/connectorsApi";
import { CONNECTORS_ENTRY } from "@/pages/settings/search/catalog/mcp";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsDataRegion } from "@/pages/settings/search/settingsOwnership";
import { AddConnectorDialog } from "./AddConnectorDialog";
import { ConnectorCard, errorText } from "./ConnectorCard";

const CALLBACK_REASONS: Record<string, string> = {
  sign_in_expired: "Sign-in expired. Connect again.",
  invalid_state: "Sign-in could not be matched to this account. Connect again.",
  oauth_not_configured: "Sign-in is not set up on this server. Ask the operator to set it up.",
  oauth_token_rejected: "The provider refused the sign-in. Connect again.",
  oauth_discovery_unreachable: "The provider could not be reached. Try again in a moment.",
  unauthenticated:
    "Sign-in finished, but you are signed in to Zof Neutral at another address. Open Zof Neutral at the address the server printed, then connect again.",
  sign_in_cancelled: "Sign-in was cancelled. Connect again when you're ready.",
  wrong_user: "This sign-in was started by another Zof Neutral account. Connect again.",
  wrong_workspace:
    "This sign-in was started in another workspace. Switch to it, or connect again here.",
};

/** The landing marker the server's sign-in callback adds to this page's URL. */
function callbackNotice(): { ok: boolean; text: string } | null {
  const params = new URLSearchParams(window.location.search);
  const status = params.get("connector_oauth");
  if (status === "connected") return { ok: true, text: "Account connected." };
  if (status !== "error") return null;
  const reason = params.get("reason") ?? "";
  return {
    ok: false,
    text: CALLBACK_REASONS[reason] ?? "Sign-in failed. Try connecting again.",
  };
}

function assignLocation(url: string) {
  window.location.assign(url);
}

export function ConnectorsSettings({
  isAdmin,
  navigate = assignLocation,
}: {
  isAdmin: boolean;
  /** Sends the browser to a provider's sign-in page. */
  navigate?: (url: string) => void;
}) {
  const [entries, setEntries] = useState<ConnectorEntry[] | null>(null);
  const [templates, setTemplates] = useState<ConnectorTemplate[]>([]);
  const [error, setError] = useState<unknown>(null);
  const [adding, setAdding] = useState(false);
  const [callback] = useState(callbackNotice);
  const registry = useMcpRegistryCatalog();
  const request = useRef(0);

  const load = useCallback(async () => {
    // A reload after a save can overlap the first read; the newest one wins.
    const id = ++request.current;
    try {
      const [data, ready] = await Promise.all([
        listConnectors(),
        isAdmin ? listTemplates() : Promise.resolve([]),
      ]);
      if (id === request.current) {
        setEntries(data);
        setTemplates(ready);
        setError(null);
      }
    } catch (e) {
      if (id === request.current) setError(e);
    }
  }, [isAdmin]);

  useEffect(() => {
    void load();
  }, [load]);

  const changed = useCallback(async () => {
    await Promise.all([load(), registry.refresh()]);
  }, [load, registry]);

  const retryable = !(error instanceof ConnectorsApiError) || error.retryable;
  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h3 className="text-sm font-medium">Connectors</h3>
          <p className="text-sm text-muted-foreground">
            {isAdmin
              ? "Add tools for this workspace and decide which run, ask first, or stay blocked."
              : "Connect your accounts and make any tool stricter for yourself."}
          </p>
        </div>
        {isAdmin && (
          <Button
            size="sm"
            {...settingsControlProps(CONNECTORS_ENTRY, "add")}
            onClick={() => setAdding(true)}
          >
            <PlusIcon />
            Add connector
          </Button>
        )}
      </div>
      {callback?.ok && (
        <p role="status" className="text-sm">
          {callback.text}
        </p>
      )}
      {callback && !callback.ok && (
        <p role="alert" className="text-sm text-destructive">
          {callback.text}
        </p>
      )}
      {error !== null && (
        <div role="alert" className="space-y-1 text-sm text-destructive">
          <p>{errorText(error)}</p>
          {retryable && (
            <Button
              size="sm"
              variant="link"
              className="px-0"
              {...settingsControlProps(CONNECTORS_ENTRY, "retry")}
              onClick={() => void load()}
            >
              Retry
            </Button>
          )}
        </div>
      )}
      {entries === null && error === null && (
        <p className="text-sm text-muted-foreground">Loading connectors…</p>
      )}
      {entries !== null && !entries.length && (
        <p className="text-sm text-muted-foreground">
          {isAdmin
            ? "No connectors yet. Add a ready-made one or your own MCP server."
            : "No connectors yet. Ask a workspace admin to add one."}
        </p>
      )}
      <SettingsDataRegion entry={CONNECTORS_ENTRY} region="connectors" className="space-y-4">
        {entries?.map((entry) =>
          isUnreadable(entry) ? (
            <div
              key={entry.id}
              className="space-y-1 rounded-md border border-destructive/40 bg-destructive/10 p-3"
            >
              <p className="text-sm font-medium">{entry.id}</p>
              <p className="text-sm text-destructive">{entry.message}</p>
            </div>
          ) : (
            <ConnectorCard
              key={entry.id}
              connector={entry}
              isAdmin={isAdmin}
              connected={registry.services.some((s) => s.id === entry.id && s.connected)}
              navigate={navigate}
              onChanged={changed}
            />
          ),
        )}
      </SettingsDataRegion>
      {isAdmin && (
        <AddConnectorDialog
          open={adding}
          templates={templates}
          onOpenChange={setAdding}
          onAdded={load}
          navigate={navigate}
        />
      )}
    </div>
  );
}

/** The Settings row: the caller's admin flag picks the view; the server enforces it anyway. */
export function ConnectorsSection() {
  const isAdmin = useIsAdmin();
  return (
    <div id="connectors" className="mt-8">
      <ConnectorsSettings isAdmin={isAdmin} />
    </div>
  );
}
