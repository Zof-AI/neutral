import { useState } from "react";
import {
  AddFlowDialog,
  AddFlowField,
  type AddFlowDone,
  type AddFlowSummary,
} from "@/components/add-flow/AddFlowDialog";
import { Input } from "@/components/ui/input";
import { withBasePath } from "@/lib/basePath";
import { integrationsPath } from "@/lib/integrationsPaths";
import {
  checkConnector,
  connectorErrorText,
  createFromUrl,
  startConnectorSignIn,
  type ConnectorCheck,
  type SignIn,
  type ToolRule,
} from "@/lib/connectorsApi";
import { MCP_SERVERS_ENTRY } from "@/pages/settings/search/catalog/integrations";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

export const SIGN_IN_WORDS: Record<SignIn, string> = {
  none: "None needed",
  bearer: "Token",
  api_key: "API key",
  oauth: "You'll sign in after adding",
  github: "Your GitHub connection",
};

const RULE_WORDS: Record<ToolRule, string> = { allow: "Allow", ask: "Ask", block: "Block" };

/** A test result in plain words: tools that only read, apart from tools that make changes. */
export function testSummary(found: ConnectorCheck): AddFlowSummary {
  const item = (tool: ConnectorCheck["tools"][number]) => ({
    name: tool.name,
    detail: tool.title ?? undefined,
    tag: RULE_WORDS[tool.default_rule],
  });
  return {
    heading: found.server_name ?? "Server found",
    facts: [
      { label: "Sign-in", value: SIGN_IN_WORDS[found.sign_in] },
      {
        label: "Tools",
        value: found.sign_in === "oauth" ? "Listed after sign-in" : String(found.tool_count),
      },
    ],
    groups: [
      { label: "Read-only", items: found.tools.filter((t) => t.risk === "read").map(item) },
      { label: "Makes changes", items: found.tools.filter((t) => t.risk !== "read").map(item) },
    ],
  };
}

function urlError(raw: string): string | undefined {
  const value = raw.trim();
  if (!value) return "Enter the server's address.";
  try {
    const url = new URL(value);
    if ((url.protocol === "https:" || url.protocol === "http:") && url.hostname) return undefined;
  } catch {
    // Falls through to the same message.
  }
  return "Use a full address, like https://mcp.example.com/mcp.";
}

function McpServerForm({
  onOpenChange,
  onAdded,
  navigate,
}: {
  onOpenChange: (open: boolean) => void;
  onAdded: () => Promise<void>;
  navigate: (url: string) => void;
}) {
  const [title, setTitle] = useState("");
  const [url, setUrl] = useState("");
  // Write-only: it lives only while the dialog is open and is never shown again.
  const [key, setKey] = useState("");
  const titleError = title.trim() ? undefined : "Enter a name.";
  const addressError = urlError(url);
  const keyError = /\s/.test(key) ? "A token can't contain spaces." : undefined;

  async function add(): Promise<AddFlowDone | void> {
    const created = await createFromUrl({ title, url, key: key || undefined });
    await onAdded();
    if (created.sign_in !== "oauth") return;
    return {
      message: `${created.title} was added. Sign in to list its tools.`,
      action: {
        label: "Connect",
        run: async () =>
          navigate(
            await startConnectorSignIn(
              created.id,
              withBasePath(integrationsPath("mcp", created.id)),
            ),
          ),
      },
    };
  }

  return (
    <AddFlowDialog
      open
      onOpenChange={onOpenChange}
      title="Add MCP server"
      help="Test the server, then add it. Tools that make changes start blocked."
      valid={!titleError && !addressError && !keyError}
      values={JSON.stringify([url.trim(), key])}
      check={async () => testSummary(await checkConnector({ url, key: key || undefined }))}
      onAdd={add}
      errorText={connectorErrorText}
    >
      <AddFlowField label="Name" error={titleError}>
        {(field) => (
          <Input
            {...field}
            {...settingsControlProps(MCP_SERVERS_ENTRY, "title")}
            placeholder="Team notes"
            maxLength={80}
            value={title}
            onChange={(e) => setTitle(e.target.value)}
          />
        )}
      </AddFlowField>
      <AddFlowField label="Server URL" error={addressError}>
        {(field) => (
          <Input
            {...field}
            {...settingsControlProps(MCP_SERVERS_ENTRY, "url")}
            inputMode="url"
            placeholder="https://mcp.example.com/mcp"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
          />
        )}
      </AddFlowField>
      <AddFlowField
        label="Token (optional)"
        hint="Only if the server asks for one. Saved as your own account."
        error={keyError}
      >
        {(field) => (
          <Input
            {...field}
            {...settingsControlProps(MCP_SERVERS_ENTRY, "key")}
            type="password"
            autoComplete="off"
            value={key}
            onChange={(e) => setKey(e.target.value)}
          />
        )}
      </AddFlowField>
    </AddFlowDialog>
  );
}

/** Adds a workspace MCP server by its URL; a page can mount it from any button. */
export function AddMcpServerDialog({
  open,
  onOpenChange,
  onAdded,
  navigate,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onAdded: () => Promise<void>;
  navigate: (url: string) => void;
}) {
  // Mounted only while open, so every visit starts empty and the token never outlives it.
  return open ? (
    <McpServerForm onOpenChange={onOpenChange} onAdded={onAdded} navigate={navigate} />
  ) : null;
}
