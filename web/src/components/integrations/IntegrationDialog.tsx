import { useEffect, useId, useRef, useState } from "react";
import { CheckIcon, EllipsisIcon, RefreshCwIcon, XIcon } from "lucide-react";
import { DIALOG_SHELL } from "@/components/add-flow/AddFlowDialog";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { withBasePath } from "@/lib/basePath";
import { connectErrorText, connectorErrorText, refreshTools } from "@/lib/connectorsApi";
import { integrationsPath, type IntegrationsTabId } from "@/lib/integrationsPaths";
import { disconnectAccount, saveAccountKey, testAccount } from "@/lib/mcpRegistry";
import { longRelativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import { INTEGRATION_DETAIL_ENTRY } from "@/pages/settings/search/catalog/integrations";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  settingsOverlayProps,
  SettingsOverlayOwner,
} from "@/pages/settings/search/settingsOwnership";
import { AppSetupDialog } from "./AppSetupDialog";
import { IntegrationLogo } from "./IntegrationLogo";
import { signInOf, type IntegrationItem } from "./integrationsModel";
import { ToolPermissions } from "./ToolPermissions";

const LAST_ERROR: Record<string, string> = {
  upstream_timeout: "it didn't answer in time",
  upstream_auth_failed: "it refused your account",
  upstream_unavailable: "it couldn't be reached",
  not_connected: "no account was connected",
  egress_refused: "Neutral isn't allowed to reach it",
};

interface DetailProps {
  item: IntegrationItem;
  isAdmin: boolean;
  /** Whether the page has an Accounts tab to link to. */
  hasAccounts: boolean;
  /** Opens the key form at once, as a card's Connect does for a key-based app. */
  startWithKey: boolean;
  /** Why the last Connect failed, or what a sign-in came back with. */
  notice: { ok: boolean; text: string } | null;
  onConnect: (item: IntegrationItem) => Promise<void>;
  onSetUp: () => void;
  onChanged: () => Promise<void>;
}

/** The state's one main action, the rest behind a menu, and what the last action answered. */
function AccountActions({
  item,
  isAdmin,
  hasAccounts,
  startWithKey,
  notice,
  onConnect,
  onSetUp,
  onChanged,
}: DetailProps) {
  const keyId = useId();
  const [editing, setEditing] = useState(startWithKey);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const { connector, service, title } = item;
  const id = connector?.id ?? service?.id;
  const signIn = signInOf(item);
  const shared = connector?.shared_account === true;
  const usesKey = !shared && (signIn === "api_key" || signIn === "bearer");
  const usesOAuth = !shared && signIn === "oauth";
  const connected = item.status === "connected";
  const reconnect = item.status === "reconnect";
  const signedIn = connected || reconnect;
  // A service the server's own file lists brings its app with it.
  const canSetUp = isAdmin && signIn === "oauth" && (connector ?? item.template) !== undefined;
  const shown = result ?? notice;

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setResult(null);
    try {
      await action();
    } catch (e) {
      setResult({ ok: false, text: connectErrorText(e, title) });
    } finally {
      setBusy(false);
    }
  }

  const connect = () => {
    if (usesKey) setEditing(!editing);
    else void run(() => onConnect(item));
  };

  const menu = {
    test: signedIn && id !== undefined && signIn !== "none",
    reconnect: connected && usesOAuth,
    replaceKey: connected && usesKey,
    appSetup: canSetUp && !item.needsSetup,
    disconnect: signedIn && (usesOAuth || usesKey),
  };
  const hasMenu = Object.values(menu).some(Boolean);

  let main;
  if (connected) {
    main = (
      <span className="flex items-center gap-1.5 text-sm">
        <CheckIcon aria-hidden className="size-4 text-success" />
        {signIn === "none" ? "Ready to use" : "Connected"}
      </span>
    );
  } else if (item.needsSetup && isAdmin) {
    main = (
      <Button
        size="sm"
        {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "setUp")}
        onClick={onSetUp}
      >
        Set up
      </Button>
    );
  } else if (signIn === "databricks") {
    main = hasAccounts ? (
      <Button asChild size="sm">
        <a
          {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "manageAccount")}
          href={withBasePath(integrationsPath("accounts"))}
        >
          Connect in Accounts
        </a>
      </Button>
    ) : null;
  } else if (shared) {
    main = null;
  } else if (reconnect) {
    main = (
      <Button
        size="sm"
        {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "reconnect")}
        disabled={busy}
        onClick={connect}
      >
        Reconnect
      </Button>
    );
  } else {
    main = (
      <Button
        size="sm"
        {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "connect")}
        disabled={busy || item.needsSetup || (item.status === "not_added" && !isAdmin)}
        onClick={connect}
      >
        Connect
      </Button>
    );
  }

  return (
    <div className="space-y-2">
      <div className="flex min-h-8 items-center gap-2">
        {main}
        {shared && !connected && (
          <span className="text-sm text-muted-foreground">
            Everyone uses one shared account, and it isn't connected yet.
          </span>
        )}
        {hasMenu && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                size="icon-sm"
                variant="ghost"
                {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "more")}
                disabled={busy}
              >
                <EllipsisIcon />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent {...settingsOverlayProps(INTEGRATION_DETAIL_ENTRY, "more")}>
              {menu.test && (
                <DropdownMenuItem
                  {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "testConnection")}
                  onSelect={() =>
                    void run(async () => {
                      const { tools } = await testAccount(id!);
                      setResult({
                        ok: true,
                        text: `It works. ${title} listed ${tools.length} tools.`,
                      });
                    })
                  }
                >
                  Test connection
                </DropdownMenuItem>
              )}
              {menu.reconnect && (
                <DropdownMenuItem
                  {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "signInAgain")}
                  onSelect={connect}
                >
                  Sign in again
                </DropdownMenuItem>
              )}
              {menu.replaceKey && (
                <DropdownMenuItem
                  {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "replaceKey")}
                  onSelect={() => setEditing(true)}
                >
                  Replace my key
                </DropdownMenuItem>
              )}
              {menu.appSetup && (
                <DropdownMenuItem
                  {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "appSetup")}
                  onSelect={onSetUp}
                >
                  Use your own app
                </DropdownMenuItem>
              )}
              {menu.disconnect && (
                <DropdownMenuItem
                  variant="destructive"
                  {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "disconnect")}
                  onSelect={() =>
                    void run(async () => {
                      await disconnectAccount(id!);
                      setEditing(false);
                      await onChanged();
                    })
                  }
                >
                  Disconnect
                </DropdownMenuItem>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      {item.needsSetup && !isAdmin && !connected && (
        <p className="text-sm text-muted-foreground">Your admin needs to set up {title} first</p>
      )}
      {editing && usesKey && id !== undefined && (
        <form
          className="space-y-2"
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
          <div className="flex gap-2">
            <Input
              id={keyId}
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "key", { runtime: title })}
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
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "saveKey")}
              disabled={busy || !key.trim()}
            >
              Save key
            </Button>
          </div>
        </form>
      )}
      {shown?.ok && (
        <p role="status" className="text-sm text-muted-foreground">
          {shown.text}
        </p>
      )}
      {shown && !shown.ok && (
        <p role="alert" className="text-sm text-destructive">
          {shown.text}
        </p>
      )}
    </div>
  );
}

/** Who makes it, where its docs are, and, once connected, how fresh its list is. */
function DetailFooter({
  item,
  isAdmin,
  onChanged,
}: {
  item: IntegrationItem;
  isAdmin: boolean;
  onChanged: () => Promise<void>;
}) {
  const [refreshing, setRefreshing] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const { connector, template } = item;
  const connected = item.status === "connected";
  const refreshed = connector?.health.tools_refreshed_at ?? null;
  const lastError = connector?.health.status === "error" ? connector.health.last_error_kind : null;

  async function refresh(id: string) {
    setRefreshing(true);
    setNotice(null);
    try {
      const found = await refreshTools(id);
      setNotice({
        ok: true,
        text: found.new.length ? `Up to date. ${found.new.length} new.` : "Up to date.",
      });
      await onChanged();
    } catch (e) {
      setNotice({ ok: false, text: connectorErrorText(e) });
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <footer className="space-y-1.5 border-t border-border pt-3 text-xs text-muted-foreground">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        {template ? (
          <>
            <span>Made by {template.vendor}</span>
            <a
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "docs")}
              className="underline underline-offset-2 hover:text-foreground"
              href={template.docs_url}
              target="_blank"
              rel="noreferrer"
            >
              Docs
            </a>
          </>
        ) : (
          connector && <span className="min-w-0 break-all">{connector.url}</span>
        )}
        {connected && refreshed !== null && (
          <span className="sm:ml-auto">Updated {longRelativeTime(refreshed * 1000)}</span>
        )}
        {connected && isAdmin && connector && (
          <Button
            size="xs"
            variant="ghost"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "refreshTools")}
            disabled={refreshing}
            onClick={() => void refresh(connector.id)}
          >
            <RefreshCwIcon className={refreshing ? "animate-spin" : undefined} />
            Refresh tools
          </Button>
        )}
      </div>
      {connected && connector?.health.tools_stale && (
        <p className="text-amber-600 dark:text-amber-500">
          This list is out of date, so everything in it is blocked until it's refreshed.
        </p>
      )}
      {connected && lastError && (
        <p>The last refresh failed: {LAST_ERROR[lastError] ?? "something went wrong"}.</p>
      )}
      {notice?.ok && <p role="status">{notice.text}</p>}
      {notice && !notice.ok && (
        <p role="alert" className="text-destructive">
          {notice.text}
        </p>
      )}
    </footer>
  );
}

/** One app's or server's details in a dialog: one action, what agents can do, and its source. */
export function IntegrationDialog({
  item,
  tab,
  redirectUri,
  startWithSetup,
  navigate,
  onClose,
  onAdded,
  ...detail
}: Omit<DetailProps, "item" | "onSetUp"> & {
  item: IntegrationItem;
  tab: IntegrationsTabId;
  redirectUri: string | null;
  /** Opens on the setup steps, as a card's Set up does. */
  startWithSetup: boolean;
  navigate: (url: string) => void;
  onClose: () => void;
  /** The setup steps added the app but did not finish; the details continue under its new id. */
  onAdded: (id: string) => Promise<void>;
}) {
  const [settingUp, setSettingUp] = useState(false);
  const header = useRef<HTMLDivElement>(null);
  const [entered, setEntered] = useState(!startWithSetup);
  // The steps open a moment after the details: opened together, the details would hide them
  // from screen readers and take their focus.
  useEffect(() => {
    if (!startWithSetup) return;
    setSettingUp(true);
    setEntered(true);
  }, [startWithSetup]);
  // Back from the steps, focus returns to the details; their Set up button was hidden meanwhile.
  const wasSettingUp = useRef(false);
  useEffect(() => {
    const back = wasSettingUp.current && !settingUp;
    wasSettingUp.current = settingUp;
    if (!back) return;
    // After the closing dialog has made its own attempt, which a hidden button can't take.
    const timer = setTimeout(() => {
      if (document.activeElement === document.body)
        header.current?.closest<HTMLElement>("[role=dialog]")?.focus();
    });
    return () => clearTimeout(timer);
  }, [settingUp]);
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent
        showCloseButton={false}
        // The setup steps show in its place, so there is only ever one dialog to look at.
        className={cn(
          DIALOG_SHELL,
          "gap-0 p-0 sm:max-w-[640px]",
          (settingUp || !entered) && "invisible",
        )}
        tabIndex={-1}
        // Focus starts on the dialog itself, not on its Close button.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          (event.currentTarget as HTMLElement).focus();
        }}
        // The page puts focus back on the card, which may have moved to another section.
        onCloseAutoFocus={(event) => event.preventDefault()}
      >
        <SettingsItem entry={INTEGRATION_DETAIL_ENTRY} className="flex min-h-0 flex-1 flex-col">
          <h2 className="sr-only">{INTEGRATION_DETAIL_ENTRY.label}</h2>
          <div ref={header} className="shrink-0 space-y-3 border-b border-border p-5 sm:px-6">
            <div className="flex items-start gap-3">
              <IntegrationLogo templateId={item.logoId} title={item.title} size="lg" />
              <div className="min-w-0 flex-1">
                <DialogTitle className="truncate pr-0">{item.title}</DialogTitle>
                <DialogDescription className="text-sm">{item.description}</DialogDescription>
              </div>
              <Button
                size="icon-sm"
                variant="ghost"
                className="mobile-touch-target"
                {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "close")}
                onClick={onClose}
              >
                <XIcon />
              </Button>
            </div>
            <AccountActions item={item} onSetUp={() => setSettingUp(true)} {...detail} />
          </div>
          <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-5 sm:px-6">
            <ToolPermissions item={item} isAdmin={detail.isAdmin} onChanged={detail.onChanged} />
            <DetailFooter item={item} isAdmin={detail.isAdmin} onChanged={detail.onChanged} />
          </div>
        </SettingsItem>
      </DialogContent>
      {settingUp && (
        <SettingsOverlayOwner entry={INTEGRATION_DETAIL_ENTRY} opener="setUp">
          <AppSetupDialog
            item={item}
            tab={tab}
            redirectUri={redirectUri}
            navigate={navigate}
            onLeave={(addedId, saved) => {
              if (addedId !== null && addedId !== item.key) void onAdded(addedId);
              else if (saved) void detail.onChanged();
              if (startWithSetup && (addedId === null || addedId === item.key)) onClose();
              setSettingUp(false);
            }}
          />
        </SettingsOverlayOwner>
      )}
    </Dialog>
  );
}
