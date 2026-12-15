import { useState } from "react";
import { PlusIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { createFromTemplate, createFromUrl, type ConnectorTemplate } from "@/lib/connectorsApi";
import { CONNECTORS_ENTRY } from "@/pages/settings/search/catalog/mcp";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsDataRegion,
  settingsOverlayProps,
} from "@/pages/settings/search/settingsOwnership";
import { errorText } from "./ConnectorCard";

export const VERIFIED_LABELS: Record<ConnectorTemplate["verified"], string> = {
  probe: "Verified by probe, sign-in pending",
  sign_in: "Verified with a real sign-in",
};

function ErrorLine({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-destructive">
      {errorText(error)}
    </p>
  );
}

function ReadyMade({
  templates,
  onAdded,
}: {
  templates: ConnectorTemplate[];
  onAdded: () => Promise<void>;
}) {
  const [adding, setAdding] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);

  async function add(template: ConnectorTemplate) {
    setAdding(template.id);
    setError(null);
    try {
      await createFromTemplate(template.id);
      await onAdded();
    } catch (e) {
      setError(e);
    } finally {
      setAdding(null);
    }
  }

  if (!templates.length) {
    return (
      <p className="text-sm text-muted-foreground">
        This server has no ready-made connectors. Add one by URL below.
      </p>
    );
  }
  return (
    <div className="space-y-2">
      <ErrorLine error={error} />
      <SettingsDataRegion entry={CONNECTORS_ENTRY} region="templates">
        <ul className="space-y-2">
          {templates.map((template) => (
            <li
              key={template.id}
              data-settings-region-row
              className="flex flex-col gap-2 rounded-md border border-border p-3 sm:flex-row sm:items-start sm:justify-between"
            >
              <div className="min-w-0 space-y-1">
                <p className="text-sm font-medium">{template.title}</p>
                <p className="text-xs text-muted-foreground">{template.description}</p>
                <p className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                  <span>Official server by {template.vendor}</span>
                  <Badge variant={template.verified === "sign_in" ? "secondary" : "outline"}>
                    {VERIFIED_LABELS[template.verified]}
                  </Badge>
                </p>
              </div>
              <Button
                size="sm"
                data-settings-row-action="add"
                aria-label={`Add ${template.title}`}
                disabled={adding !== null}
                onClick={() => void add(template)}
              >
                <PlusIcon />
                {adding === template.id ? "Adding…" : "Add"}
              </Button>
            </li>
          ))}
        </ul>
      </SettingsDataRegion>
    </div>
  );
}

function ByUrl({ onAdded }: { onAdded: () => Promise<void> }) {
  const [title, setTitle] = useState("");
  const [url, setUrl] = useState("");
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  return (
    <form
      className="space-y-3"
      onSubmit={(e) => {
        e.preventDefault();
        setBusy(true);
        setError(null);
        createFromUrl({ title, url, key: key || undefined })
          .then(async () => {
            setKey("");
            await onAdded();
          })
          // The key is cleared on failure too: it is write-only and never kept in the page.
          .catch((err: unknown) => {
            setKey("");
            setError(err);
          })
          .finally(() => setBusy(false));
      }}
    >
      <Input
        {...settingsControlProps(CONNECTORS_ENTRY, "title")}
        placeholder="Name"
        value={title}
        onChange={(e) => setTitle(e.target.value)}
      />
      <Input
        {...settingsControlProps(CONNECTORS_ENTRY, "url")}
        inputMode="url"
        placeholder="https://mcp.example.com/mcp"
        value={url}
        onChange={(e) => setUrl(e.target.value)}
      />
      <Input
        {...settingsControlProps(CONNECTORS_ENTRY, "key")}
        type="password"
        autoComplete="off"
        placeholder="Key (optional)"
        value={key}
        onChange={(e) => setKey(e.target.value)}
      />
      <p className="text-xs text-muted-foreground">
        We check that the server answers as MCP before adding it. A key is saved as your own account
        and never shown again.
      </p>
      <ErrorLine error={error} />
      <Button
        type="submit"
        size="sm"
        {...settingsControlProps(CONNECTORS_ENTRY, "check")}
        disabled={busy || !title.trim() || !url.trim()}
      >
        {busy ? "Checking…" : "Check and add"}
      </Button>
    </form>
  );
}

export function AddConnectorDialog({
  open,
  templates,
  onOpenChange,
  onAdded,
}: {
  open: boolean;
  templates: ConnectorTemplate[];
  onOpenChange: (open: boolean) => void;
  onAdded: () => Promise<void>;
}) {
  const added = async () => {
    await onAdded();
    onOpenChange(false);
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        {...settingsOverlayProps(CONNECTORS_ENTRY, "add")}
        className="max-h-[85vh] overflow-y-auto sm:max-w-lg"
      >
        <DialogHeader>
          <DialogTitle>Add connector</DialogTitle>
          <DialogDescription>
            Tools start at safe rules: writes are blocked until you allow them. Change any rule
            after adding.
          </DialogDescription>
        </DialogHeader>
        <section className="space-y-2">
          <h4 className="text-sm font-medium">Ready-made</h4>
          <ReadyMade templates={templates} onAdded={added} />
        </section>
        <section className="space-y-2">
          <h4 className="text-sm font-medium">Add by URL</h4>
          <ByUrl onAdded={added} />
        </section>
      </DialogContent>
    </Dialog>
  );
}
