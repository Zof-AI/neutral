import { useId, useState } from "react";
import { AlertTriangleIcon, CheckCircle2Icon, KeyRoundIcon, RefreshCwIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { withBasePath } from "@/lib/basePath";
import {
  asToolRule,
  ConnectorsApiError,
  memberMayChoose,
  refreshTools,
  setMyRule,
  setOAuthClient,
  setWorkspaceRule,
  startConnectorSignIn,
  workspaceFloor,
  type ConnectorToolView,
  type ConnectorView,
  type ToolRule,
} from "@/lib/connectorsApi";
import { registryRequest } from "@/lib/mcpRegistry";
import { CONNECTORS_ENTRY } from "@/pages/settings/search/catalog/mcp";
import { SettingsDataRegion } from "@/pages/settings/search/settingsOwnership";
import { ToolRuleSelect } from "./ToolRuleSelect";

const ERROR_KINDS: Record<string, string> = {
  upstream_timeout: "the server did not answer in time",
  upstream_auth_failed: "the server refused the account; reconnect it",
  upstream_unavailable: "the server could not list its tools",
  not_connected: "no account is connected to list tools",
  egress_refused: "the address is outside this server's allowed network",
  connector_unavailable: "it needs a sign-in this server cannot do yet",
};

const SIGN_IN_LABELS: Record<ConnectorView["sign_in"], string> = {
  none: "No sign-in",
  api_key: "API key",
  bearer: "Key",
  oauth: "OAuth sign-in",
  github: "GitHub connection",
};

export function errorText(error: unknown): string {
  if (error instanceof ConnectorsApiError) return error.message;
  return "Something went wrong. Try again in a moment.";
}

function when(seconds: number): string {
  return new Date(seconds * 1000).toLocaleString();
}

function HealthLine({ connector }: { connector: ConnectorView }) {
  const { health } = connector;
  return (
    <div className="space-y-1 text-xs text-muted-foreground">
      {health.status === "error" && health.last_error_kind && (
        <p className="flex items-center gap-1 text-destructive">
          <AlertTriangleIcon className="size-3.5 shrink-0" />
          Last error: {ERROR_KINDS[health.last_error_kind] ?? health.last_error_kind}.
        </p>
      )}
      {health.status === "ok" && (
        <p className="flex items-center gap-1">
          <CheckCircle2Icon className="size-3.5 shrink-0 text-emerald-600" />
          Healthy
        </p>
      )}
      <p>
        {health.last_ok_at ? `Last success: ${when(health.last_ok_at)}` : "Not reached yet"}
        {health.tools_refreshed_at && !health.tools_stale
          ? ` · Tools listed ${when(health.tools_refreshed_at)}`
          : ""}
      </p>
      {health.tools_stale && (
        <p className="text-amber-600 dark:text-amber-500">
          Tool list is stale, so its tools are blocked. Refresh tools to use them again.
        </p>
      )}
    </div>
  );
}

function ToolRow({
  connector,
  tool,
  isAdmin,
  onSaved,
}: {
  connector: ConnectorView;
  tool: ConnectorToolView;
  isAdmin: boolean;
  onSaved: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function save(rule: ToolRule) {
    setBusy(true);
    setSaved(false);
    setError(null);
    try {
      if (isAdmin) await setWorkspaceRule(connector.id, tool.name, rule);
      else await setMyRule(connector.id, tool.name, rule);
      await onSaved();
      setSaved(true);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <li className="flex flex-col gap-2 py-2 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <p className="flex flex-wrap items-center gap-2 text-sm">
          <span className="font-mono break-all">{tool.name}</span>
          {tool.risk && <Badge variant="outline">{tool.risk}</Badge>}
          {tool.needs_review && <Badge variant="destructive">Needs review</Badge>}
        </p>
        <p className="text-xs text-muted-foreground">
          Now: {tool.effective_rule} · {tool.reason}
        </p>
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        {saved && (
          <span role="status" className="text-xs text-muted-foreground">
            Saved
          </span>
        )}
        {isAdmin ? (
          <ToolRuleSelect
            label={`Workspace rule for ${tool.name}`}
            field="workspaceRule"
            value={asToolRule(tool.workspace_rule)}
            placeholder="No rule; set one"
            disabled={busy}
            onChange={(rule) => void save(rule)}
          />
        ) : (
          <ToolRuleSelect
            label={`My rule for ${tool.name}`}
            field="myRule"
            value={asToolRule(tool.my_rule)}
            placeholder={`Workspace rule (${workspaceFloor(tool)})`}
            allowed={(rule) => memberMayChoose(tool, rule)}
            disabled={busy}
            onChange={(rule) => void save(rule)}
          />
        )}
      </div>
    </li>
  );
}

/** A member's own account for a connector: OAuth sign-in, or a write-only key. */
function AccountControls({
  connector,
  connected,
  navigate,
  onChanged,
}: {
  connector: ConnectorView;
  connected: boolean;
  navigate: (url: string) => void;
  onChanged: () => Promise<void>;
}) {
  const [key, setKey] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const keyId = useId();
  if (connector.shared_account) {
    return <p className="text-xs text-muted-foreground">Everyone uses one shared account.</p>;
  }
  if (connector.sign_in === "github") {
    return (
      <a
        className="text-xs underline"
        data-settings-row-action="manageAccount"
        href={withBasePath("/settings/integrations")}
      >
        Uses your GitHub connection. Manage it in Sandbox Integrations
      </a>
    );
  }
  if (connector.sign_in === "none") return null;

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (e) {
      setError(e instanceof Error && !(e instanceof ConnectorsApiError) ? e.message : errorText(e));
    } finally {
      setBusy(false);
    }
  }

  if (connector.sign_in === "oauth") {
    const signIn = () =>
      void run(async () => {
        navigate(await startConnectorSignIn(connector.id, window.location.pathname));
      });
    return (
      <div className="space-y-1">
        {connected ? (
          <Button
            size="sm"
            variant="outline"
            data-settings-row-action="reconnect"
            disabled={busy}
            onClick={signIn}
          >
            Reconnect
          </Button>
        ) : (
          <Button
            size="sm"
            variant="outline"
            data-settings-row-action="connect"
            disabled={busy}
            onClick={signIn}
          >
            Connect
          </Button>
        )}
        {connected && connector.token_expires_at != null && (
          <p className="text-xs text-muted-foreground">
            Token expires {when(connector.token_expires_at)}
          </p>
        )}
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}
      </div>
    );
  }
  return (
    <div className="space-y-2">
      {connected ? (
        <Button
          size="sm"
          variant="outline"
          data-settings-row-action="replaceKey"
          disabled={busy}
          onClick={() => setEditing(!editing)}
        >
          <KeyRoundIcon />
          Replace my key
        </Button>
      ) : (
        <Button
          size="sm"
          variant="outline"
          data-settings-row-action="addKey"
          disabled={busy}
          onClick={() => setEditing(!editing)}
        >
          <KeyRoundIcon />
          Add my key
        </Button>
      )}
      {editing && (
        <form
          className="flex flex-col gap-2 sm:flex-row"
          onSubmit={(e) => {
            e.preventDefault();
            void run(async () => {
              await registryRequest(`/${encodeURIComponent(connector.id)}/connection`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ token: key }),
              });
              setKey("");
              setEditing(false);
              await onChanged();
            });
          }}
        >
          <label htmlFor={keyId} className="sr-only">
            Key for {connector.title}
          </label>
          <Input
            id={keyId}
            data-settings-row-field="key"
            type="password"
            autoComplete="off"
            value={key}
            onChange={(e) => setKey(e.target.value)}
            placeholder="Paste your key"
          />
          <Button
            size="sm"
            type="submit"
            data-settings-row-action="saveKey"
            disabled={busy || !key.trim()}
          >
            Save key
          </Button>
        </form>
      )}
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}

/** Admin form for the connector's own OAuth app, when the server cannot register one itself. */
function OAuthAppForm({ connector }: { connector: ConnectorView }) {
  const [open, setOpen] = useState(false);
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const idField = useId();
  const secretField = useId();
  if (connector.sign_in !== "oauth") return null;
  return (
    <div className="space-y-2">
      <Button
        size="sm"
        variant="ghost"
        data-settings-row-action="setOAuthApp"
        onClick={() => setOpen(!open)}
      >
        Set OAuth app
      </Button>
      {open && (
        <form
          className="grid gap-2 sm:grid-cols-[1fr_1fr_auto]"
          onSubmit={(e) => {
            e.preventDefault();
            setBusy(true);
            setError(null);
            setNotice(null);
            setOAuthClient(connector.id, clientId, secret || undefined)
              .then(() => {
                setClientId("");
                setSecret("");
                setOpen(false);
                setNotice("OAuth app saved. Members can connect now.");
              })
              .catch((err: unknown) => setError(errorText(err)))
              .finally(() => setBusy(false));
          }}
        >
          <label htmlFor={idField} className="sr-only">
            Client ID for {connector.title}
          </label>
          <Input
            id={idField}
            data-settings-row-field="clientId"
            autoComplete="off"
            placeholder="Client ID"
            value={clientId}
            onChange={(e) => setClientId(e.target.value)}
          />
          <label htmlFor={secretField} className="sr-only">
            Client secret for {connector.title}
          </label>
          <Input
            id={secretField}
            data-settings-row-field="clientSecret"
            type="password"
            autoComplete="off"
            placeholder="Client secret (optional)"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
          />
          <Button
            size="sm"
            type="submit"
            data-settings-row-action="saveOAuthApp"
            disabled={busy || !clientId.trim()}
          >
            Save OAuth app
          </Button>
        </form>
      )}
      {notice && (
        <p role="status" className="text-xs text-muted-foreground">
          {notice}
        </p>
      )}
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}

export function ConnectorCard({
  connector,
  isAdmin,
  connected,
  navigate,
  onChanged,
}: {
  connector: ConnectorView;
  isAdmin: boolean;
  connected: boolean;
  navigate: (url: string) => void;
  onChanged: () => Promise<void>;
}) {
  const titleId = useId();
  const [refreshing, setRefreshing] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const needsReview = connector.tools.some((t) => t.needs_review);

  async function refresh() {
    setRefreshing(true);
    setNotice(null);
    setError(null);
    try {
      const summary = await refreshTools(connector.id);
      setNotice(
        `Tools refreshed: ${summary.listed} listed, ${summary.new.length} new, ` +
          `${summary.changed.length} changed, ${summary.removed.length} removed.`,
      );
      await onChanged();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <section aria-labelledby={titleId} className="space-y-3 rounded-md border border-border p-3">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-1">
          <h4 className="flex flex-wrap items-center gap-2 text-sm font-medium">
            <span id={titleId}>{connector.title}</span>
            <Badge variant="secondary">
              {connector.source === "template" ? "Ready-made" : "Custom"}
            </Badge>
            {needsReview && <Badge variant="destructive">Needs review</Badge>}
          </h4>
          <p className="text-xs break-all text-muted-foreground">{connector.url}</p>
          <p className="text-xs text-muted-foreground">{SIGN_IN_LABELS[connector.sign_in]}</p>
          {isAdmin && connector.url_query_set && (
            <p className="text-xs text-muted-foreground">A key in the URL is set</p>
          )}
        </div>
        {isAdmin && (
          <Button
            size="sm"
            variant="outline"
            data-settings-row-action="refreshTools"
            disabled={refreshing}
            onClick={() => void refresh()}
          >
            <RefreshCwIcon className={refreshing ? "animate-spin" : undefined} />
            Refresh tools
          </Button>
        )}
      </div>
      <HealthLine connector={connector} />
      <AccountControls
        connector={connector}
        connected={connected}
        navigate={navigate}
        onChanged={onChanged}
      />
      {isAdmin && <OAuthAppForm connector={connector} />}
      {notice && (
        <p role="status" className="text-xs text-muted-foreground">
          {notice}
        </p>
      )}
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      {connector.tools.length ? (
        <SettingsDataRegion entry={CONNECTORS_ENTRY} region="tools">
          <ul className="divide-y divide-border">
            {connector.tools.map((tool) => (
              <ToolRow
                key={tool.name}
                connector={connector}
                tool={tool}
                isAdmin={isAdmin}
                onSaved={onChanged}
              />
            ))}
          </ul>
        </SettingsDataRegion>
      ) : (
        <p className="text-xs text-muted-foreground">
          {isAdmin
            ? "No tools listed yet. Connect an account, then refresh tools."
            : "No tools listed yet. Ask a workspace admin to refresh tools."}
        </p>
      )}
    </section>
  );
}
