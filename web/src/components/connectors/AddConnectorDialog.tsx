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
import { createFromTemplate, type ConnectorTemplate } from "@/lib/connectorsApi";
import { CONNECTORS_ENTRY } from "@/pages/settings/search/catalog/mcp";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsDataRegion,
  SettingsOverlayOwner,
  settingsOverlayProps,
} from "@/pages/settings/search/settingsOwnership";
import { AddMcpServerDialog } from "./AddMcpServerDialog";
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
        This server has no ready-made connectors. Add an MCP server above.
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

function assignLocation(url: string) {
  window.location.assign(url);
}

export function AddConnectorDialog({
  open,
  templates,
  onOpenChange,
  onAdded,
  navigate = assignLocation,
}: {
  open: boolean;
  templates: ConnectorTemplate[];
  onOpenChange: (open: boolean) => void;
  onAdded: () => Promise<void>;
  /** Sends the browser to a provider's sign-in page. */
  navigate?: (url: string) => void;
}) {
  // The server form replaces this list on screen; closing it ends the whole add.
  const [server, setServer] = useState(false);
  const close = (next: boolean) => {
    if (next) return;
    setServer(false);
    onOpenChange(false);
  };
  const added = async () => {
    await onAdded();
    onOpenChange(false);
  };
  return (
    <>
      <Dialog open={open && !server} onOpenChange={close}>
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
          <section className="flex items-center justify-between gap-3">
            <div className="min-w-0">
              <h4 className="text-sm font-medium">Your own server</h4>
              <p className="text-xs text-muted-foreground">Any MCP server you can reach by URL.</p>
            </div>
            <Button
              size="sm"
              variant="outline"
              {...settingsControlProps(CONNECTORS_ENTRY, "byUrl")}
              onClick={() => setServer(true)}
            >
              <PlusIcon />
              Add MCP server
            </Button>
          </section>
          <section className="space-y-2">
            <h4 className="text-sm font-medium">Ready-made</h4>
            <ReadyMade templates={templates} onAdded={added} />
          </section>
        </DialogContent>
      </Dialog>
      <SettingsOverlayOwner entry={CONNECTORS_ENTRY} opener="add">
        <AddMcpServerDialog
          open={open && server}
          onOpenChange={close}
          onAdded={onAdded}
          navigate={navigate}
        />
      </SettingsOverlayOwner>
    </>
  );
}
