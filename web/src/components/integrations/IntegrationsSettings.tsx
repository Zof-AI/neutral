import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { PlusIcon, SearchIcon } from "lucide-react";
import { AddMcpServerDialog } from "@/components/connectors/AddMcpServerDialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useMcpRegistryCatalog } from "@/hooks/useMcpRegistry";
import { withBasePath } from "@/lib/basePath";
import { integrationsPath, POPUP_PARAM } from "@/lib/integrationsPaths";
import {
  ConnectorsApiError,
  connectErrorText,
  connectorErrorText,
  createFromTemplate,
  listConnectors,
  listTemplates,
  startConnectorSignIn,
  type ConnectorEntry,
  type ConnectorTemplate,
} from "@/lib/connectorsApi";
import { accountSignInUrl, providerSignInUrl } from "@/lib/mcpRegistry";
import { useLocation, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import {
  CONNECTORS_ENTRY,
  CONNECTORS_OFF_ENTRY,
  INTEGRATIONS_TABS_ENTRY,
  MCP_SERVERS_ENTRY,
} from "@/pages/settings/search/catalog/integrations";
import { settingsEntryById } from "@/pages/settings/search/catalog";
import { settingsRevealer } from "@/pages/settings/search/catalog/types";
import { parseSettingsHash, settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  SettingsDataRegion,
  SettingsOverlayOwner,
} from "@/pages/settings/search/settingsOwnership";
import { AppCard, ServerRow } from "./IntegrationCard";
import { IntegrationDialog } from "./IntegrationDialog";
import {
  filterItems,
  integrationLists,
  parseTab,
  splitApps,
  TAB_LABELS,
  type IntegrationItem,
  type IntegrationsTab,
} from "./integrationsModel";

const CALLBACK_REASONS: Record<string, string> = {
  sign_in_expired: "Sign-in expired. Connect again.",
  invalid_state: "That sign-in didn't match your account. Connect again.",
  oauth_not_configured:
    "Sign-in isn't ready here yet. Ask the person who runs Zof Neutral to finish setting it up.",
  oauth_token_rejected: "The provider refused the sign-in. Connect again.",
  oauth_discovery_unreachable: "The provider could not be reached. Try again in a moment.",
  unauthenticated:
    "Sign-in finished, but you are signed in to Zof Neutral at another address. Open Zof Neutral at the address the server printed, then connect again.",
  sign_in_cancelled: "Sign-in was cancelled. Connect again when you're ready.",
  wrong_user: "This sign-in was started by another Zof Neutral account. Connect again.",
  wrong_workspace:
    "This sign-in was started in another workspace. Switch to it, or connect again here.",
};

interface Notice {
  /** The app or server the sign-in was for, when the callback says. */
  key: string | null;
  ok: boolean;
  text: string;
}

// Markers a GitHub or Databricks sign-in adds; on Accounts, that tab's own rows read them.
const ACCOUNT_MARKERS = ["github", "databricks"];

/** What a provider's sign-in callback added to this page's URL, in plain words. */
function callbackNotice(params: URLSearchParams): Notice | null {
  const item = params.get("item");
  const status = params.get("connector_oauth");
  const key = params.get("connector") ?? item;
  if (status === "connected") return { key, ok: true, text: "You're connected." };
  if (status === "error") {
    const reason = params.get("reason") ?? "";
    return {
      key,
      ok: false,
      text: CALLBACK_REASONS[reason] ?? "Sign-in didn't finish. Try connecting again.",
    };
  }
  const values = [...params]
    .filter(([name]) => name.startsWith("mcp-") || ACCOUNT_MARKERS.includes(name))
    .map(([, value]) => value);
  if (values.includes("error")) {
    return { key: item, ok: false, text: "Sign-in didn't finish. Try connecting again." };
  }
  return values.includes("connected") ? { key: item, ok: true, text: "You're connected." } : null;
}

/** This page's query without a sign-in callback's markers, or null when it has none. */
function withoutCallback(params: URLSearchParams): URLSearchParams | null {
  const markers = [...params.keys()].filter(
    (key) => key === "connector_oauth" || key.startsWith("mcp-") || ACCOUNT_MARKERS.includes(key),
  );
  if (!markers.length) return null;
  const next = new URLSearchParams(params);
  for (const key of [...markers, "connector", "reason"]) next.delete(key);
  return next;
}

/** The tab a Settings search result is on, from the catalog entry its URL hash names. */
function tabOfHash(hash: string): IntegrationsTab | null {
  let id = parseSettingsHash(hash)?.id;
  // Follows revealers up to the tab list; the catalog keeps the chain short.
  for (let depth = 0; id && depth < 4; depth += 1) {
    const entry = settingsEntryById(id);
    if (!entry || entry.section !== "integrations") return null;
    const revealer = settingsRevealer(entry);
    if (!revealer) return null;
    if (revealer.id === INTEGRATIONS_TABS_ENTRY.id) {
      return (
        (Object.keys(TAB_LABELS) as IntegrationsTab[]).find(
          (tab) => TAB_LABELS[tab] === revealer.choice,
        ) ?? null
      );
    }
    id = revealer.id;
  }
  return null;
}

function assignLocation(url: string) {
  window.location.assign(url);
}

const CONNECTORS_LOCAL_DOCS = "https://github.com/Zof-AI/zof-neutral#connectors-on-your-machine";

/** Connectors need the credential store's key; say how to get one instead of hiding the page. */
function ConnectorsOffNotice({ isAdmin }: { isAdmin: boolean }) {
  if (!isAdmin) {
    return (
      <p className="text-sm text-muted-foreground">
        Connectors are off on this server. Ask your admin to turn them on.
      </p>
    );
  }
  return (
    <SettingsItem entry={CONNECTORS_OFF_ENTRY}>
      <AdminOffNotice />
    </SettingsItem>
  );
}

function AdminOffNotice() {
  return (
    <div className="space-y-2 text-sm text-muted-foreground">
      <p className="text-foreground">Connectors are off on this server.</p>
      <p>
        They need a key to encrypt each sign-in. <code>zof-neutral server</code> makes one for you
        when it runs on this machine (localhost). On a shared server, set{" "}
        <code>ZOF_NEUTRAL_CREDENTIAL_CIPHER</code> to <code>vault</code>, <code>kms</code>,{" "}
        <code>azure</code> or <code>local</code>, and{" "}
        <code>ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET</code> for sign-ins, then restart the server. If
        they are set, the server log says what failed.
      </p>
      <a
        {...settingsControlProps(CONNECTORS_OFF_ENTRY)}
        className="underline"
        href={CONNECTORS_LOCAL_DOCS}
        target="_blank"
        rel="noreferrer"
      >
        How to turn on connectors
      </a>
    </div>
  );
}

function useIntegrationsData(enabled: boolean, isAdmin: boolean) {
  const registry = useMcpRegistryCatalog(enabled);
  const [connectors, setConnectors] = useState<ConnectorEntry[] | null>(null);
  const [templates, setTemplates] = useState<ConnectorTemplate[]>([]);
  const [redirectUri, setRedirectUri] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const request = useRef(0);
  const load = useCallback(async () => {
    // A reload after a save can overlap the first read; the newest one wins.
    const id = ++request.current;
    try {
      const [list, ready] = await Promise.all([
        listConnectors(),
        // Members only use templates for descriptions, so a failure there costs them nothing.
        isAdmin ? listTemplates() : listTemplates().catch(() => []),
      ]);
      if (id === request.current) {
        setConnectors(list.data);
        setRedirectUri(list.oauth_redirect_uri ?? null);
        setTemplates(ready);
        setError(null);
      }
    } catch (e) {
      if (id === request.current) setError(e);
    }
  }, [isAdmin]);
  useEffect(() => {
    if (enabled) void load();
  }, [enabled, load]);
  const { refresh } = registry;
  const reload = useCallback(async () => {
    await Promise.all([load(), refresh()]);
  }, [load, refresh]);
  const lists = useMemo(
    () =>
      integrationLists({
        connectors: connectors ?? [],
        templates,
        services: registry.services,
        includeTemplates: isAdmin,
      }),
    [connectors, templates, registry.services, isAdmin],
  );
  return {
    lists,
    redirectUri,
    loading: (connectors === null && error === null) || registry.loading,
    error,
    registryError: registry.error,
    load,
    reload,
  };
}

/** A search box: the magnifier, around the input each tab owns. */
function SearchBox({ children }: { children: ReactNode }) {
  return (
    <div className="relative w-full sm:max-w-xs">
      <SearchIcon
        aria-hidden
        className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground"
      />
      {children}
    </div>
  );
}

function StateLine({ children }: { children: ReactNode }) {
  return <p className="text-sm text-muted-foreground">{children}</p>;
}

function LoadError({
  error,
  registryError,
  children,
}: {
  error: unknown;
  registryError: string | null;
  /** The tab's Retry button, shown when retrying can help. */
  children: ReactNode;
}) {
  if (error === null && !registryError) return null;
  const retryable = error === null || !(error instanceof ConnectorsApiError) || error.retryable;
  return (
    <div role="alert" className="space-y-1 text-sm text-destructive">
      <p>{error !== null ? connectorErrorText(error) : registryError}</p>
      {retryable && children}
    </div>
  );
}

function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="space-y-2">
      <h3 className="text-sm font-medium text-muted-foreground">{title}</h3>
      {children}
    </section>
  );
}

const GRID = "grid grid-cols-1 gap-3 @lg/list:grid-cols-2 @4xl/list:grid-cols-3";

export interface IntegrationsSettingsProps {
  /** The server has connectors on (`mcp` in `enabled_connections`). */
  mcpOn: boolean;
  isAdmin: boolean;
  /** Sandbox account providers the server lists; the Accounts tab shows when there are any. */
  providers: readonly string[];
  /** The Accounts tab's content. */
  accounts: ReactNode;
  /** Sends the browser to a provider's sign-in page. */
  navigate?: (url: string) => void;
}

/** Settings → Integrations: Apps, MCP servers and Accounts, the tab and selection in the URL. */
export function IntegrationsSettings({
  mcpOn,
  isAdmin,
  providers,
  accounts,
  navigate = assignLocation,
}: IntegrationsSettingsProps) {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const hasAccounts = providers.length > 0;
  const hasConnectorTabs = mcpOn || isAdmin || !hasAccounts;
  const tabs: IntegrationsTab[] = [
    ...(hasConnectorTabs ? (["apps", "mcp"] as const) : []),
    ...(hasAccounts ? (["accounts"] as const) : []),
  ];
  const fallback: IntegrationsTab =
    !mcpOn && hasAccounts
      ? "accounts"
      : ACCOUNT_MARKERS.some((marker) => params.has(marker)) && hasAccounts
        ? "accounts"
        : "apps";
  const asked = parseTab(params.get("tab")) ?? tabOfHash(location.hash);
  const data = useIntegrationsData(mcpOn, isAdmin);
  const askedTab = asked && tabs.includes(asked) ? asked : fallback;
  const askedItem = params.get("item");
  const holds = (items: readonly IntegrationItem[]) => items.some((i) => i.key === askedItem);
  // A link from elsewhere knows the item but not which of the two lists it is in.
  const tab: IntegrationsTab =
    askedTab === "mcp" && !holds(data.lists.servers) && holds(data.lists.apps)
      ? "apps"
      : askedTab === "apps" && !holds(data.lists.apps) && holds(data.lists.servers)
        ? "mcp"
        : askedTab;
  const selectedKey = tab === "accounts" ? null : askedItem;

  const [query, setQuery] = useState<Record<IntegrationsTab, string>>({
    apps: "",
    mcp: "",
    accounts: "",
  });
  const [adding, setAdding] = useState(false);
  const [connecting, setConnecting] = useState<string | null>(null);
  // An error belongs to the app it happened to, and shows only there.
  const [connectError, setConnectError] = useState<{ key: string; text: string } | null>(null);
  // A card's Connect on a key-based app opens its details with the key form ready.
  const [keyFor, setKeyFor] = useState<string | null>(null);
  const [setupFor, setSetupFor] = useState<string | null>(null);
  const [notice, setNotice] = useState(() => (tab === "accounts" ? null : callbackNotice(params)));
  const lastOpened = useRef<string | null>(null);

  const update = useCallback(
    (change: (next: URLSearchParams) => void, replace = false) => {
      const next = new URLSearchParams(params);
      change(next);
      setParams(next, { replace });
    },
    [params, setParams],
  );

  const replaceParams = useReplaceSearchParams();
  useEffect(() => {
    // A pop-up's opener polls this URL for the outcome, so it must stay there.
    if (params.has(POPUP_PARAM) || tab === "accounts") return;
    const next = withoutCallback(params);
    if (!next) return;
    setNotice(callbackNotice(params));
    void replaceParams(next);
  }, [params, replaceParams, tab]);

  const selectTab = (value: string) => {
    const next = parseTab(value);
    if (!next) return;
    setConnectError(null);
    setNotice(null);
    update((p) => {
      p.set("tab", next);
      p.delete("item");
    }, true);
  };

  const open = useCallback(
    (key: string) => {
      lastOpened.current = key;
      update((p) => {
        p.set("tab", tab);
        p.set("item", key);
      });
    },
    [tab, update],
  );

  const close = useCallback(() => {
    setKeyFor(null);
    setSetupFor(null);
    setConnectError(null);
    setNotice(null);
    update((p) => p.delete("item"));
  }, [update]);

  // The dialog takes focus while it is open; closing it returns focus to the card.
  useEffect(() => {
    if (selectedKey) {
      lastOpened.current = selectedKey;
      return;
    }
    const key = lastOpened.current;
    if (!key) return;
    document.querySelector<HTMLElement>(`[data-integration-key="${CSS.escape(key)}"]`)?.focus();
  }, [selectedKey]);

  /** Keeps the open details on an app that now has its own id. */
  const follow = useCallback(
    async (from: string, id: string) => {
      await data.reload();
      if (selectedKey === from) update((p) => p.set("item", id), true);
    },
    [data, selectedKey, update],
  );

  const connect = useCallback(
    async (item: IntegrationItem) => {
      let { connector } = item;
      let key = item.key;
      setConnectError(null);
      setNotice(null);
      try {
        if (!connector && item.template) {
          // First Connect on a suggested app adds it, so there is no separate add step.
          connector = await createFromTemplate(item.template.id);
          key = connector.id;
          await follow(item.key, key);
        }
        const id = connector?.id ?? item.service?.id;
        if (!id) return;
        const signIn = connector?.sign_in ?? item.service?.auth;
        if (signIn === "oauth" && !connector?.shared_account) {
          const back = withBasePath(integrationsPath(tab, id));
          navigate(
            connector
              ? await startConnectorSignIn(id, back)
              : await accountSignInUrl(item.service!, back),
          );
          return;
        }
        if (signIn === "github") {
          navigate(providerSignInUrl("github", withBasePath(integrationsPath(tab, id))));
          return;
        }
        setKeyFor(signIn === "api_key" || signIn === "bearer" ? id : null);
        open(id);
      } catch (e) {
        setConnectError({ key, text: connectErrorText(e, item.title) });
        // A server that turns out to need setup says so from now on.
        if (e instanceof ConnectorsApiError && e.reason === "oauth_client_required") {
          await data.reload();
        }
      }
    },
    [data, follow, navigate, open, tab],
  );

  const connectFromCard = (item: IntegrationItem) => {
    setConnecting(item.key);
    void connect(item).finally(() => setConnecting(null));
  };

  const setUp = (item: IntegrationItem) => {
    setConnectError(null);
    setNotice(null);
    setSetupFor(item.key);
    open(item.key);
  };

  const lookup = (items: readonly IntegrationItem[]) =>
    selectedKey ? (items.find((item) => item.key === selectedKey) ?? null) : null;

  const errorFor = (item: IntegrationItem) =>
    connectError?.key === item.key
      ? connectError.text
      : notice && !notice.ok && notice.key === item.key
        ? notice.text
        : null;

  const detailFor = (item: IntegrationItem | null) => {
    if (!item) return null;
    const error = errorFor(item);
    return (
      <IntegrationDialog
        key={item.key}
        item={item}
        tab={tab}
        isAdmin={isAdmin}
        hasAccounts={hasAccounts}
        redirectUri={data.redirectUri}
        startWithKey={keyFor === item.key}
        startWithSetup={setupFor === item.key}
        notice={
          error !== null ? { ok: false, text: error } : notice?.key === item.key ? notice : null
        }
        navigate={navigate}
        onClose={close}
        onConnect={connect}
        onChanged={data.reload}
        onAdded={(id) => follow(item.key, id)}
      />
    );
  };

  // Only a sign-in result that names no app on this page has nowhere better to show.
  const placed =
    notice?.key != null &&
    [...data.lists.apps, ...data.lists.servers].some((i) => i.key === notice.key);
  const notices = notice && !placed && !data.loading && (
    <div className="mb-4">
      {notice.ok && (
        <p role="status" className="text-sm">
          {notice.text}
        </p>
      )}
      {!notice.ok && (
        <p role="alert" className="text-sm text-destructive">
          {notice.text}
        </p>
      )}
    </div>
  );

  const off = <ConnectorsOffNotice isAdmin={isAdmin} />;

  const appsTab = () => {
    const shown = filterItems(data.lists.apps, query.apps);
    const { connected, suggested } = splitApps(shown);
    return (
      <SettingsItem entry={CONNECTORS_ENTRY}>
        <h2 className="sr-only">{CONNECTORS_ENTRY.label}</h2>
        {notices}
        {detailFor(lookup(data.lists.apps))}
        <div className="space-y-6">
          <SearchBox>
            <Input
              type="search"
              autoComplete="off"
              placeholder="Search apps"
              className="pl-8"
              {...settingsControlProps(CONNECTORS_ENTRY, "search")}
              value={query.apps}
              onChange={(e) => setQuery((q) => ({ ...q, apps: e.target.value }))}
            />
          </SearchBox>
          <LoadError error={data.error} registryError={data.registryError}>
            <Button
              size="sm"
              variant="link"
              className="px-0"
              {...settingsControlProps(CONNECTORS_ENTRY, "retry")}
              onClick={() => void data.reload()}
            >
              Retry
            </Button>
          </LoadError>
          {data.loading && data.lists.apps.length === 0 ? (
            <StateLine>Loading apps…</StateLine>
          ) : data.lists.apps.length === 0 ? (
            data.error === null && (
              <StateLine>
                {isAdmin
                  ? "This server has no ready-made apps. Add your own on the MCP servers tab."
                  : "No apps yet. Ask a workspace admin to add one."}
              </StateLine>
            )
          ) : shown.length === 0 ? (
            <StateLine>No apps match your search.</StateLine>
          ) : (
            <div className="@container/list space-y-6">
              {connected.length > 0 && (
                <Group title="Connected">
                  <SettingsDataRegion entry={CONNECTORS_ENTRY} region="connected">
                    <ul className={GRID}>
                      {connected.map((item) => (
                        <AppCard
                          key={item.key}
                          item={item}
                          selected={item.key === selectedKey}
                          connecting={connecting === item.key}
                          canConnect={isAdmin || item.status !== "not_added"}
                          onOpen={() => open(item.key)}
                          isAdmin={isAdmin}
                          error={errorFor(item)}
                          onConnect={() => connectFromCard(item)}
                          onSetUp={() => setUp(item)}
                        />
                      ))}
                    </ul>
                  </SettingsDataRegion>
                </Group>
              )}
              {suggested.length > 0 && (
                <Group title="Suggested">
                  <SettingsDataRegion entry={CONNECTORS_ENTRY} region="suggested">
                    <ul className={GRID}>
                      {suggested.map((item) => (
                        <AppCard
                          key={item.key}
                          item={item}
                          selected={item.key === selectedKey}
                          connecting={connecting === item.key}
                          canConnect={isAdmin || item.status !== "not_added"}
                          onOpen={() => open(item.key)}
                          isAdmin={isAdmin}
                          error={errorFor(item)}
                          onConnect={() => connectFromCard(item)}
                          onSetUp={() => setUp(item)}
                        />
                      ))}
                    </ul>
                  </SettingsDataRegion>
                </Group>
              )}
            </div>
          )}
        </div>
      </SettingsItem>
    );
  };

  const mcpTab = () => {
    const shown = filterItems(data.lists.servers, query.mcp);
    return (
      <SettingsItem entry={MCP_SERVERS_ENTRY}>
        <h2 className="sr-only">{MCP_SERVERS_ENTRY.label}</h2>
        {notices}
        {detailFor(lookup(data.lists.servers))}
        <div className="space-y-6">
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            <SearchBox>
              <Input
                type="search"
                autoComplete="off"
                placeholder="Search MCP servers"
                className="pl-8"
                {...settingsControlProps(MCP_SERVERS_ENTRY, "search")}
                value={query.mcp}
                onChange={(e) => setQuery((q) => ({ ...q, mcp: e.target.value }))}
              />
            </SearchBox>
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                {...settingsControlProps(MCP_SERVERS_ENTRY, "add")}
                onClick={() => setAdding(true)}
              >
                <PlusIcon />
                Add MCP server
              </Button>
            )}
          </div>
          <LoadError error={data.error} registryError={data.registryError}>
            <Button
              size="sm"
              variant="link"
              className="px-0"
              {...settingsControlProps(MCP_SERVERS_ENTRY, "retry")}
              onClick={() => void data.reload()}
            >
              Retry
            </Button>
          </LoadError>
          {data.lists.unreadable.map((entry) => (
            <div
              key={entry.id}
              className="space-y-1 rounded-xl border border-destructive/40 bg-destructive/10 p-3"
            >
              <p className="text-sm font-medium">{entry.id}</p>
              <p className="text-sm text-destructive">{entry.message}</p>
            </div>
          ))}
          {data.loading && data.lists.servers.length === 0 ? (
            <StateLine>Loading MCP servers…</StateLine>
          ) : data.lists.servers.length === 0 ? (
            data.error === null && (
              <StateLine>
                {isAdmin
                  ? "No MCP servers yet. Add one by its URL."
                  : "No MCP servers yet. Ask a workspace admin to add one."}
              </StateLine>
            )
          ) : shown.length === 0 ? (
            <StateLine>No MCP servers match your search.</StateLine>
          ) : (
            <Group title="Active">
              <SettingsDataRegion entry={MCP_SERVERS_ENTRY} region="active">
                <ul className="space-y-2">
                  {shown.map((item) => (
                    <ServerRow
                      key={item.key}
                      item={item}
                      selected={item.key === selectedKey}
                      onOpen={() => open(item.key)}
                    />
                  ))}
                </ul>
              </SettingsDataRegion>
            </Group>
          )}
        </div>
        {isAdmin && (
          <SettingsOverlayOwner entry={MCP_SERVERS_ENTRY} opener="add">
            <AddMcpServerDialog
              open={adding}
              onOpenChange={setAdding}
              onAdded={data.reload}
              navigate={navigate}
            />
          </SettingsOverlayOwner>
        )}
      </SettingsItem>
    );
  };

  return (
    // The tab panels sit inside the tab list's row, as Settings search expects of a tab list.
    <SettingsItem entry={INTEGRATIONS_TABS_ENTRY}>
      <Tabs
        value={tab}
        onValueChange={selectTab}
        componentId="settings.integrations.tab"
        className="gap-5"
      >
        <div>
          <h1 className="text-xl font-semibold tracking-tight">{INTEGRATIONS_TABS_ENTRY.label}</h1>
          <p className="mt-1 text-sm text-muted-foreground max-md:hidden">
            {hasAccounts
              ? INTEGRATIONS_TABS_ENTRY.description
              : "Apps and MCP servers your agents can use."}
          </p>
        </div>
        {tabs.length > 1 && (
          <TabsList
            variant="line"
            className="w-full justify-start border-b border-border px-0"
            {...settingsControlProps(INTEGRATIONS_TABS_ENTRY, "tab")}
          >
            {tabs.map((id) => (
              <TabsTrigger
                key={id}
                value={id}
                className="flex-none"
                data-testid={`integrations-tab-${id}`}
              >
                {TAB_LABELS[id]}
              </TabsTrigger>
            ))}
          </TabsList>
        )}
        {hasConnectorTabs && (
          <>
            <TabsContent value="apps">{mcpOn ? appsTab() : off}</TabsContent>
            <TabsContent value="mcp">{mcpOn ? mcpTab() : off}</TabsContent>
          </>
        )}
        {hasAccounts && <TabsContent value="accounts">{accounts}</TabsContent>}
      </Tabs>
    </SettingsItem>
  );
}
