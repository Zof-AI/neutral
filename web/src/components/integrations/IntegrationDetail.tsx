import { useId, useState, type Ref } from "react";
import { AlertTriangleIcon, KeyRoundIcon, RefreshCwIcon, XIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ToolRuleSelect } from "@/components/connectors/ToolRuleSelect";
import { withBasePath } from "@/lib/basePath";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  asToolRule,
  connectorErrorText,
  memberMayChoose,
  refreshTools,
  setMyRule,
  setOAuthClient,
  setWorkspaceRule,
  workspaceFloor,
  type ConnectorToolView,
  type ConnectorView,
  type ToolRisk,
  type ToolRule,
} from "@/lib/connectorsApi";
import { integrationsPath } from "@/lib/integrationsPaths";
import { disconnectAccount, saveAccountKey, testAccount } from "@/lib/mcpRegistry";
import { INTEGRATION_DETAIL_ENTRY } from "@/pages/settings/search/catalog/integrations";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsDataRegion } from "@/pages/settings/search/settingsOwnership";
import { IntegrationLogo } from "./IntegrationLogo";
import { toolGroup, type IntegrationItem } from "./integrationsModel";

const ERROR_KINDS: Record<string, string> = {
  upstream_timeout: "the server did not answer in time",
  upstream_auth_failed: "the server refused the account; reconnect it",
  upstream_unavailable: "the server could not list its tools",
  not_connected: "no account is connected to list tools",
  egress_refused: "the address is outside this server's allowed network",
  connector_unavailable: "it needs a sign-in this server cannot do yet",
};

const STATUS_WORDS: Record<IntegrationItem["status"], string> = {
  connected: "Connected",
  reconnect: "Reconnect needed",
  not_connected: "Not connected",
  not_added: "Not added yet",
};

const RULE_WORDS: Record<ToolRule, string> = { allow: "Allow", ask: "Ask", block: "Block" };

function when(seconds: number): string {
  return new Date(seconds * 1000).toLocaleString();
}

/** What signs the viewer in, in plain words. */
function signInWords(item: IntegrationItem): string {
  const signIn = item.connector?.sign_in ?? item.template?.sign_in ?? item.service?.auth;
  if (item.connector?.shared_account) return "One shared account for everyone";
  switch (signIn) {
    case "oauth":
      return "Sign in with your account";
    case "api_key":
    case "bearer":
      return "Your own key";
    case "github":
      return "Your GitHub connection";
    case "databricks":
      return "Your Databricks connection";
    default:
      return "No sign-in needed";
  }
}

function Notice({ text, error }: { text: string | null; error?: boolean }) {
  if (!text) return null;
  return error ? (
    <p role="alert" className="text-xs text-destructive">
      {text}
    </p>
  ) : (
    <p role="status" className="text-xs text-muted-foreground">
      {text}
    </p>
  );
}

/** The viewer's own account: connect, a write-only key, test and disconnect. */
function AccountActions({
  item,
  isAdmin,
  startWithKey,
  onConnect,
  onChanged,
}: {
  item: IntegrationItem;
  isAdmin: boolean;
  startWithKey: boolean;
  onConnect: (item: IntegrationItem) => Promise<void>;
  onChanged: () => Promise<void>;
}) {
  const keyId = useId();
  const [editing, setEditing] = useState(startWithKey);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const { connector, service, template } = item;
  const id = connector?.id ?? service?.id;
  const connected = item.status === "connected" || item.status === "reconnect";

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await action();
    } catch (e) {
      setError(connectorErrorText(e));
    } finally {
      setBusy(false);
    }
  }

  if (!id) {
    // A ready-made app nobody added yet: Connect adds it, then signs in.
    return isAdmin && template ? (
      <div className="space-y-2">
        <Button
          size="sm"
          {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "connect")}
          disabled={busy}
          onClick={() => void run(() => onConnect(item))}
        >
          Connect
        </Button>
        <Notice text={error} error />
      </div>
    ) : (
      <p className="text-xs text-muted-foreground">Ask a workspace admin to add this app.</p>
    );
  }

  const signIn = connector?.sign_in ?? service?.auth;
  const shared = connector?.shared_account === true;
  const usesKey = !shared && (signIn === "api_key" || signIn === "bearer");
  const usesOAuth = !shared && signIn === "oauth";
  const usesProvider = signIn === "github" || signIn === "databricks";

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-2">
        {usesOAuth &&
          (connected ? (
            <Button
              size="sm"
              variant="outline"
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "reconnect")}
              disabled={busy}
              onClick={() => void run(() => onConnect(item))}
            >
              Reconnect
            </Button>
          ) : (
            <Button
              size="sm"
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "connect")}
              disabled={busy}
              onClick={() => void run(() => onConnect(item))}
            >
              Connect
            </Button>
          ))}
        {usesKey &&
          (connected ? (
            <Button
              size="sm"
              variant="outline"
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "replaceKey")}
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
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "addKey")}
              disabled={busy}
              onClick={() => setEditing(!editing)}
            >
              <KeyRoundIcon />
              Add my key
            </Button>
          ))}
        {connected && signIn !== "none" && !usesProvider && (
          <Button
            size="sm"
            variant="outline"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "test")}
            disabled={busy}
            onClick={() =>
              void run(async () => {
                const { tools } = await testAccount(id);
                setNotice(`It works. ${tools.length} tools listed.`);
              })
            }
          >
            Test connection
          </Button>
        )}
        {connected && (usesOAuth || usesKey) && (
          <Button
            size="sm"
            variant="ghost"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "disconnect")}
            disabled={busy}
            onClick={() =>
              void run(async () => {
                await disconnectAccount(id);
                setEditing(false);
                await onChanged();
              })
            }
          >
            Disconnect
          </Button>
        )}
      </div>
      {usesProvider && (
        <p className="text-xs text-muted-foreground">
          Uses your {signIn === "github" ? "GitHub" : "Databricks"} connection.{" "}
          <a
            className="underline"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "manageAccount")}
            href={withBasePath(integrationsPath("accounts"))}
          >
            Manage in Accounts
          </a>
        </p>
      )}
      {shared && <p className="text-xs text-muted-foreground">Everyone uses one shared account.</p>}
      {connected && usesOAuth && connector?.token_expires_at != null && (
        <p className="text-xs text-muted-foreground">
          Token expires {when(connector.token_expires_at)}
        </p>
      )}
      {editing && usesKey && (
        <form
          className="grid gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void run(async () => {
              await saveAccountKey(id, key);
              setKey("");
              setEditing(false);
              await onChanged();
            });
          }}
        >
          <label htmlFor={keyId} className="text-xs font-medium">
            Key
          </label>
          <Input
            id={keyId}
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "key", { runtime: item.title })}
            type="password"
            autoComplete="off"
            autoFocus
            value={key}
            onChange={(e) => setKey(e.target.value)}
            placeholder="Paste your key"
          />
          <Button
            size="sm"
            type="submit"
            className="justify-self-start"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "saveKey")}
            disabled={busy || !key.trim()}
          >
            Save key
          </Button>
        </form>
      )}
      <Notice text={notice} />
      <Notice text={error} error />
    </div>
  );
}

/** Admin tools for a workspace connector: list its tools again, or give it an OAuth app. */
function AdminActions({
  connector,
  onChanged,
}: {
  connector: ConnectorView;
  onChanged: () => Promise<void>;
}) {
  const formId = useId();
  const [refreshing, setRefreshing] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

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
      setError(connectorErrorText(e));
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-2">
        <Button
          size="sm"
          variant="outline"
          {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "refreshTools")}
          disabled={refreshing}
          onClick={() => void refresh()}
        >
          <RefreshCwIcon className={refreshing ? "animate-spin" : undefined} />
          Refresh tools
        </Button>
        {connector.sign_in === "oauth" && (
          <Button
            size="sm"
            variant="ghost"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "setOAuthApp")}
            onClick={() => setFormOpen(!formOpen)}
          >
            Set OAuth app
          </Button>
        )}
      </div>
      {formOpen && (
        <form
          className="grid gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            setSaving(true);
            setError(null);
            setNotice(null);
            setOAuthClient(connector.id, clientId, secret || undefined)
              .then(() => {
                setClientId("");
                setSecret("");
                setFormOpen(false);
                setNotice("OAuth app saved. Members can connect now.");
              })
              .catch((err: unknown) => setError(connectorErrorText(err)))
              .finally(() => setSaving(false));
          }}
        >
          <label htmlFor={`${formId}-client`} className="text-xs font-medium">
            Client ID
          </label>
          <Input
            id={`${formId}-client`}
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "clientId", {
              runtime: connector.title,
            })}
            autoComplete="off"
            value={clientId}
            onChange={(e) => setClientId(e.target.value)}
          />
          <label htmlFor={`${formId}-secret`} className="text-xs font-medium">
            Client secret
          </label>
          <Input
            id={`${formId}-secret`}
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "clientSecret", {
              runtime: connector.title,
            })}
            type="password"
            autoComplete="off"
            placeholder="Optional"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
          />
          <Button
            size="sm"
            type="submit"
            className="justify-self-start"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "saveOAuthApp")}
            disabled={saving || !clientId.trim()}
          >
            Save OAuth app
          </Button>
        </form>
      )}
      <Notice text={notice} />
      <Notice text={error} error />
    </div>
  );
}

function HealthNotes({ connector }: { connector: ConnectorView }) {
  const { health } = connector;
  const failed = health.status === "error" && health.last_error_kind;
  if (!failed && !health.tools_stale) return null;
  return (
    <div className="space-y-1 text-xs">
      {failed && (
        <p className="flex items-center gap-1 text-destructive">
          <AlertTriangleIcon className="size-3.5 shrink-0" />
          Last error: {ERROR_KINDS[health.last_error_kind!] ?? "the server failed"}.
        </p>
      )}
      {health.tools_stale && (
        <p className="text-amber-600 dark:text-amber-500">
          Tool list is out of date, so its tools are blocked. Refresh tools to use them again.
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
      setError(connectorErrorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <li className="flex items-center justify-between gap-3 py-2">
      <div className="min-w-0">
        <p className="flex flex-wrap items-center gap-1.5 text-sm">
          <span className="font-mono text-xs break-all">{tool.name}</span>
          {tool.risk === "destructive" && <Badge variant="outline">Destructive</Badge>}
          {tool.needs_review && <Badge variant="destructive">Needs review</Badge>}
        </p>
        {!isAdmin && tool.my_rule === null && (
          <p className="text-xs text-muted-foreground">
            Workspace rule: {RULE_WORDS[workspaceFloor(tool)]}
          </p>
        )}
        <Notice text={error} error />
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
            placeholder="Set a rule"
            disabled={busy}
            onChange={(rule) => void save(rule)}
          />
        ) : (
          <ToolRuleSelect
            label={`My rule for ${tool.name}`}
            field="myRule"
            value={asToolRule(tool.my_rule)}
            placeholder={`Workspace (${RULE_WORDS[workspaceFloor(tool)]})`}
            allowed={(rule) => memberMayChoose(tool, rule)}
            disabled={busy}
            onChange={(rule) => void save(rule)}
          />
        )}
      </div>
    </li>
  );
}

const GROUPS = [
  { id: "read", label: "Read-only" },
  { id: "change", label: "Makes changes" },
] as const;

function grouped<T extends { risk: ToolRisk | null }>(tools: readonly T[]) {
  return GROUPS.map((group) => ({
    ...group,
    tools: tools.filter((tool) => toolGroup(tool.risk) === group.id),
  })).filter((group) => group.tools.length > 0);
}

function ToolGroups({
  item,
  isAdmin,
  onChanged,
}: {
  item: IntegrationItem;
  isAdmin: boolean;
  onChanged: () => Promise<void>;
}) {
  const { connector, template, service } = item;
  if (connector) {
    if (!connector.tools.length) {
      return (
        <p className="text-xs text-muted-foreground">
          {isAdmin
            ? "No tools listed yet. Connect an account, then refresh tools."
            : "No tools listed yet. Connect your account, or ask an admin to refresh tools."}
        </p>
      );
    }
    return (
      <div className="space-y-4">
        {grouped(connector.tools).map((group) => (
          <section key={group.id} aria-label={group.label}>
            <h4 className="text-xs font-medium text-muted-foreground">
              {group.label} · {group.tools.length}
            </h4>
            <SettingsDataRegion entry={INTEGRATION_DETAIL_ENTRY} region="tools">
              <ul className="divide-y divide-border">
                {group.tools.map((tool) => (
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
          </section>
        ))}
      </div>
    );
  }
  if (template) {
    // Rules can be changed once the app is added; until then, show where each tool starts.
    return (
      <div className="space-y-4">
        {grouped(template.tools).map((group) => (
          <section key={group.id} aria-label={group.label}>
            <h4 className="text-xs font-medium text-muted-foreground">
              {group.label} · {group.tools.length}
            </h4>
            <ul className="divide-y divide-border">
              {group.tools.map((tool) => (
                <li key={tool.name} className="flex items-center justify-between gap-3 py-2">
                  <span className="font-mono text-xs break-all">{tool.name}</span>
                  <span className="text-xs text-muted-foreground">
                    Starts at {RULE_WORDS[tool.default_rule]}
                  </span>
                </li>
              ))}
            </ul>
          </section>
        ))}
      </div>
    );
  }
  if (service?.tools.length) {
    return (
      <section aria-label="Tools">
        <h4 className="text-xs font-medium text-muted-foreground">
          Tools · {service.tools.length}
        </h4>
        <ul className="divide-y divide-border">
          {service.tools.map((tool) => (
            <li key={tool} className="py-2 font-mono text-xs break-all">
              {tool}
            </li>
          ))}
        </ul>
      </section>
    );
  }
  return <p className="text-xs text-muted-foreground">This server lists no tools.</p>;
}

/** One app's or server's details: its sign-in, its account and a rule for each tool. */
export function IntegrationDetail({
  item,
  isAdmin,
  startWithKey,
  headingRef,
  onClose,
  onConnect,
  onChanged,
}: {
  item: IntegrationItem;
  isAdmin: boolean;
  /** Opens the key form at once, as a card's Connect does for a key-based app. */
  startWithKey: boolean;
  headingRef: Ref<HTMLHeadingElement>;
  onClose: () => void;
  onConnect: (item: IntegrationItem) => Promise<void>;
  onChanged: () => Promise<void>;
}) {
  const titleId = useId();
  const server = useServerInfo();
  const noSignIn = server !== "loading" && server.login_url === null;
  const { connector } = item;
  return (
    <div className="space-y-5 rounded-xl border border-border bg-card p-4">
      <div className="flex items-start gap-3">
        <IntegrationLogo templateId={item.logoId} title={item.title} size="lg" />
        <div className="min-w-0 flex-1">
          <h3
            id={titleId}
            ref={headingRef}
            tabIndex={-1}
            className="truncate text-base font-semibold outline-none"
          >
            {item.title}
          </h3>
          <p className="text-xs text-muted-foreground">{item.description}</p>
        </div>
        <Button
          size="icon-sm"
          variant="ghost"
          {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "close")}
          onClick={onClose}
        >
          <XIcon />
        </Button>
      </div>
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
        <dt className="text-muted-foreground">Status</dt>
        <dd className={item.status === "reconnect" ? "text-destructive" : undefined}>
          {STATUS_WORDS[item.status]}
        </dd>
        <dt className="text-muted-foreground">Sign-in</dt>
        <dd>{signInWords(item)}</dd>
        {item.template && (
          <>
            <dt className="text-muted-foreground">Made by</dt>
            <dd>{item.template.vendor}</dd>
          </>
        )}
        {connector && connector.source !== "template" && (
          <>
            <dt className="text-muted-foreground">Address</dt>
            <dd className="break-all">{connector.url}</dd>
          </>
        )}
      </dl>
      <div className="space-y-3">
        <AccountActions
          // A new item starts its own forms; nothing typed carries over.
          key={item.key}
          item={item}
          isAdmin={isAdmin}
          startWithKey={startWithKey}
          onConnect={onConnect}
          onChanged={onChanged}
        />
        {isAdmin && connector && <AdminActions connector={connector} onChanged={onChanged} />}
      </div>
      {connector && <HealthNotes connector={connector} />}
      <div className="space-y-2">
        <h4 className="text-sm font-medium">Tools</h4>
        <p className="text-xs text-muted-foreground">
          {isAdmin
            ? "Choose which tools run, ask first, or stay blocked for everyone."
            : "You can make a tool stricter for yourself."}
        </p>
        {noSignIn && (
          <p className="text-xs text-muted-foreground">
            This server has no sign-in, so Ask is only a reminder: an agent on this machine could
            approve its own request. Use Block for anything it must not do.
          </p>
        )}
        <ToolGroups item={item} isAdmin={isAdmin} onChanged={onChanged} />
      </div>
    </div>
  );
}
