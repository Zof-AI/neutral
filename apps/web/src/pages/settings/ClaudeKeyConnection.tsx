import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  type ClaudeKeyStatus,
  fetchClaudeKeyStatus,
  removeClaudeKey,
  saveClaudeKey,
} from "@/lib/claudeKey";
import { SettingsEntryLabel, SettingsItem } from "./search/SettingsItem";
import { CLAUDE_KEY_CONNECTION_ENTRY as entry } from "./search/catalog/integrations";
import { settingsControlProps } from "./search/settingsControl";

/**
 * The person's own Claude API key for Claude Code in their sandboxes. The server keeps it and
 * adds it to each model call, so it never enters a sandbox; this page never shows it again.
 */
export function ClaudeKeyConnection() {
  const [status, setStatus] = useState<ClaudeKeyStatus | null | "loading">("loading");
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setStatus(await fetchClaudeKeyStatus());
    } catch {
      setStatus(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const save = async () => {
    setBusy(true);
    setError(null);
    const saved = await saveClaudeKey(draft.trim()).catch(() => ({
      ok: false as const,
      reason: "Couldn't save the key. Try again.",
    }));
    if (saved.ok) setDraft("");
    else setError(saved.reason);
    await refresh();
    setBusy(false);
  };

  const remove = async () => {
    setBusy(true);
    setError(null);
    await removeClaudeKey().catch(() => setError("Couldn't remove the key. Try again."));
    await refresh();
    setBusy(false);
  };

  if (status === "loading" || status === null) {
    return (
      <SettingsItem entry={entry}>
        <SettingsEntryLabel entry={entry} labelClassName="text-sm" />
        <p className="text-sm text-muted-foreground">
          {status === "loading" ? "Checking…" : "Claude key status is unavailable."}
        </p>
      </SettingsItem>
    );
  }
  if (!status.enabled) return null;

  return (
    <SettingsItem entry={entry} className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
        <SettingsEntryLabel
          entry={entry}
          labelClassName="text-sm"
          className="flex-1"
          description={
            status.connected
              ? "Your key is saved. New sandboxes use it for Claude Code. It never enters a sandbox."
              : entry.description
          }
        />
        <div className="flex shrink-0 items-center gap-2">
          {status.connected ? (
            <Button
              variant="ghost"
              size="sm"
              className="h-9"
              {...settingsControlProps(entry, "remove")}
              disabled={busy}
              data-testid="claude-key-remove"
              onClick={() => void remove()}
            >
              Remove key
            </Button>
          ) : (
            <form
              className="flex items-center gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                if (draft.trim()) void save();
              }}
            >
              <Input
                {...settingsControlProps(entry, "key")}
                type="password"
                autoComplete="off"
                spellCheck={false}
                placeholder="sk-ant-api…"
                className="h-9 w-64"
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                data-testid="claude-key-input"
              />
              <Button
                type="submit"
                size="sm"
                className="h-9"
                {...settingsControlProps(entry, "save")}
                disabled={busy || !draft.trim()}
                data-testid="claude-key-save"
              >
                Save key
              </Button>
            </form>
          )}
        </div>
      </div>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </SettingsItem>
  );
}
