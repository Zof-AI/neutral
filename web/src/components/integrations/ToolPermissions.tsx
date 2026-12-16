import { useId, useState } from "react";
import { ChevronRightIcon, SearchIcon } from "lucide-react";
import { RuleChoice } from "@/components/connectors/RuleChoice";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import {
  asToolRule,
  connectorErrorText,
  looserThan,
  setMyRules,
  setWorkspaceRules,
  type ToolRule,
} from "@/lib/connectorsApi";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { cn } from "@/lib/utils";
import { INTEGRATION_DETAIL_ENTRY } from "@/pages/settings/search/catalog/integrations";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsDataRegion } from "@/pages/settings/search/settingsOwnership";
import { itemTools, toolGroup, type IntegrationItem, type ItemTool } from "./integrationsModel";

const GROUPS = [
  { id: "read", label: "Can look", hint: "Reads only. Nothing changes." },
  { id: "change", label: "Can change", hint: "Creates, edits or deletes things." },
] as const;

const SEARCH_FROM = 13;

const RULE_WORDS: Record<ToolRule, string> = {
  allow: "Allowed",
  ask: "Asks first",
  block: "Blocked",
};

/** The one rule every tool has, or null when they differ. */
function sharedRule(tools: readonly ItemTool[]): ToolRule | null {
  const first = asToolRule(tools[0]?.rule ?? null);
  return tools.every((tool) => tool.rule === first) ? first : null;
}

/** The strictest limit among tools, which a choice for all of them must respect. */
function sharedLimit(tools: readonly ItemTool[]): ToolRule {
  return tools.reduce<ToolRule>(
    (limit, tool) => (looserThan(limit, tool.limit) ? tool.limit : limit),
    "allow",
  );
}

const LIMIT_WORDS: Record<ToolRule, string> = {
  allow: "",
  ask: "Admin's limit: Ask",
  block: "Blocked by admin",
};

function ToolRow({
  tool,
  editable,
  onChange,
}: {
  tool: ItemTool;
  editable: boolean;
  onChange: (rule: ToolRule) => void;
}) {
  const rule = asToolRule(tool.rule);
  const limitId = useId();
  const limited = editable && tool.limit !== "allow";
  return (
    <li className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5 py-2">
      <div className="min-w-0 flex-1 basis-28">
        <p className="flex flex-wrap items-center gap-1.5 text-sm">
          <span className="min-w-0 break-words">{tool.label}</span>
          {tool.risk === "destructive" && <Badge variant="outline">Can delete</Badge>}
          {tool.needsReview && <Badge variant="outline">New</Badge>}
        </p>
        <p className="font-mono text-[11px] break-all text-muted-foreground">{tool.name}</p>
        {limited && (
          <p id={limitId} className="text-xs text-muted-foreground">
            {LIMIT_WORDS[tool.limit]}
          </p>
        )}
      </div>
      {editable ? (
        <RuleChoice
          label={tool.label}
          value={rule}
          limit={tool.limit}
          limitId={limited ? limitId : undefined}
          onChange={onChange}
        />
      ) : (
        <span className="text-xs text-muted-foreground">{RULE_WORDS[rule ?? "block"]}</span>
      )}
    </li>
  );
}

function ToolGroup({
  label,
  hint,
  tools,
  all,
  searching,
  editable,
  onSave,
}: {
  label: string;
  hint: string;
  /** The tools the search leaves. */
  tools: readonly ItemTool[];
  /** Every tool of the group, which the group's own choice sets. */
  all: readonly ItemTool[];
  searching: boolean;
  editable: boolean;
  onSave: (tools: readonly ItemTool[], rule: ToolRule) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const listId = useId();
  const open = expanded || searching;
  const shared = sharedRule(all);
  const limit = sharedLimit(all);
  const limitId = useId();
  return (
    <div data-settings-region-row className="rounded-xl border border-border">
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 p-3">
        <button
          type="button"
          data-settings-row-action="expand"
          aria-expanded={open}
          aria-controls={listId}
          className="-m-1 flex min-w-0 flex-1 basis-44 items-center gap-2 rounded-md p-1 text-left focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
          onClick={() => setExpanded(!expanded)}
        >
          <ChevronRightIcon
            aria-hidden
            className={cn(
              "size-4 shrink-0 text-muted-foreground transition-transform",
              open && "rotate-90",
            )}
          />
          <span className="min-w-0">
            <span className="block text-sm font-medium">
              {label} <span className="font-normal text-muted-foreground">· {all.length}</span>
            </span>
            <span className="block text-xs text-muted-foreground">{hint}</span>
          </span>
        </button>
        <div className="flex items-center gap-2">
          {editable && limit !== "allow" && (
            <span id={limitId} className="sr-only">
              {LIMIT_WORDS[limit]}
            </span>
          )}
          {shared === null && <span className="text-xs text-muted-foreground">Mixed</span>}
          {editable ? (
            <RuleChoice
              label={`Everything under ${label}`}
              value={shared}
              limit={limit}
              limitId={editable && limit !== "allow" ? limitId : undefined}
              askLabel="Ask first"
              onChange={(rule) => onSave(all, rule)}
            />
          ) : (
            shared !== null && (
              <span className="text-xs text-muted-foreground">{RULE_WORDS[shared]}</span>
            )
          )}
        </div>
      </div>
      {open && (
        <SettingsDataRegion entry={INTEGRATION_DETAIL_ENTRY} region="tools">
          <ul id={listId} className="divide-y divide-border border-t border-border px-3">
            {tools.map((tool) => (
              <ToolRow
                key={tool.name}
                tool={tool}
                editable={editable}
                onChange={(rule) => onSave([tool], rule)}
              />
            ))}
          </ul>
        </SettingsDataRegion>
      )}
    </div>
  );
}

/** What agents can do with one app or server, and the rule for each part of it. */
export function ToolPermissions({
  item,
  isAdmin,
  onChanged,
}: {
  item: IntegrationItem;
  isAdmin: boolean;
  onChanged: () => Promise<void>;
}) {
  const server = useServerInfo();
  const noSignIn = server !== "loading" && server.login_url === null;
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { connector } = item;
  const tools = itemTools(item, isAdmin);
  const connected = item.status === "connected" || item.status === "reconnect";
  const editable = connected && connector !== undefined;
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const matches = (tool: ItemTool) => {
    const text = `${tool.label} ${tool.name}`.toLowerCase();
    return words.every((word) => text.includes(word));
  };
  const groups = GROUPS.map((group) => {
    const all = tools.filter((tool) => toolGroup(tool.risk) === group.id);
    return { ...group, all, shown: all.filter(matches) };
  }).filter((group) => group.shown.length > 0);

  async function save(changed: readonly ItemTool[], rule: ToolRule) {
    // The choices stay focusable while one saves, so the keyboard keeps its place.
    if (!connector || busy) return;
    setBusy(true);
    setError(null);
    try {
      const rules = Object.fromEntries(changed.map((tool) => [tool.name, rule]));
      await (isAdmin ? setWorkspaceRules : setMyRules)(connector.id, rules);
      await onChanged();
    } catch (e) {
      setError(connectorErrorText(e));
    } finally {
      setBusy(false);
    }
  }

  const note = !connected
    ? "You can set these after connecting."
    : editable
      ? isAdmin
        ? "Applies to everyone here."
        : "Only for you. Your admin sets the limit."
      : "Set by the person who runs Neutral.";

  return (
    <section aria-label="What agents can do" className="space-y-3">
      <div>
        <h3 className="text-sm font-medium">What agents can do</h3>
        {tools.length > 0 && <p className="text-xs text-muted-foreground">{note}</p>}
        {tools.length > 0 && noSignIn && (
          <p className="text-xs text-muted-foreground">
            This server has no sign-in, so Ask is only a reminder: an agent on this machine could
            approve its own request. Use Block for anything it must not do.
          </p>
        )}
      </div>
      {tools.length >= SEARCH_FROM && (
        <div className="relative">
          <SearchIcon
            aria-hidden
            className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground"
          />
          <Input
            type="search"
            autoComplete="off"
            placeholder="Search"
            className="pl-8"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "searchTools")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
      )}
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      {tools.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {!connected
            ? `${item.title} lists what it can do once you connect.`
            : isAdmin && connector
              ? "Nothing listed yet. Choose Refresh tools below."
              : "Nothing listed yet. Ask your admin to refresh it."}
        </p>
      ) : groups.length === 0 ? (
        <p className="text-sm text-muted-foreground">Nothing matches your search.</p>
      ) : (
        <SettingsDataRegion
          entry={INTEGRATION_DETAIL_ENTRY}
          region="groups"
          className={cn("space-y-2", !connected && "opacity-70")}
        >
          {groups.map((group) => (
            <ToolGroup
              key={group.id}
              label={group.label}
              hint={group.hint}
              tools={group.shown}
              all={group.all}
              searching={words.length > 0}
              editable={editable}
              onSave={(changed, rule) => void save(changed, rule)}
            />
          ))}
        </SettingsDataRegion>
      )}
    </section>
  );
}
