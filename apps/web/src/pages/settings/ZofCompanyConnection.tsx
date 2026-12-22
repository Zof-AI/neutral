import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { ZofConnectFailure } from "@/components/zof/ConnectToZof";
import { useThirdEyeAdmin } from "@/hooks/useZofThirdEyeVariant";
import {
  fetchZofStatus,
  openZofConsole,
  startZofConnect,
  ZOF_STATUS_QUERY_KEY,
  zofNeedsCredentialStore,
  type ZofStatus,
} from "@/lib/zofTests";
import { SettingsEntryLabel, SettingsItem } from "./search/SettingsItem";
import { SettingsOwner } from "./search/settingsOwnership";
import { ZOF_COMPANY_CONNECTION_ENTRY as entry } from "./search/catalog/integrations";
import { settingsControlProps } from "./search/settingsControl";

const NOT_CONNECTED: Partial<Record<ZofStatus["state"], string>> = {
  not_connected: "This workspace isn't connected to Zof yet.",
  revoked: "Zof was disconnected from this workspace.",
  expired: "This workspace's Zof connection expired.",
};

/**
 * The workspace's company connection, the same one the Tests page reads. Shown only once Zof
 * is set up on this server and its state is known, so it never offers a connect that can't work.
 */
export function ZofCompanyConnection() {
  const isAdmin = useThirdEyeAdmin();
  const { data: status } = useQuery({
    queryKey: ZOF_STATUS_QUERY_KEY,
    queryFn: ({ signal }) => fetchZofStatus(signal),
    enabled: isAdmin !== null,
    staleTime: 30_000,
    retry: false,
  });
  const note = status && NOT_CONNECTED[status.state];
  if (isAdmin === null || !status || (!status.connected && !note)) return null;
  return (
    <SettingsItem entry={entry} className="flex flex-col items-start gap-3">
      <SettingsEntryLabel entry={entry} labelClassName="text-sm" />
      {status.connected ? (
        <p role="status" className="text-sm">
          Connected to {status.companyName ?? "your Zof company"}.
        </p>
      ) : isAdmin && zofNeedsCredentialStore(status) ? (
        <p role="status" className="text-sm text-muted-foreground">
          <SettingsOwner entry={entry} part="setupGuide">
            <ZofConnectFailure code="credential_store_not_configured" />
          </SettingsOwner>
        </p>
      ) : isAdmin ? (
        <ConnectWorkspace note={note ?? ""} />
      ) : (
        <p role="status" className="text-sm text-muted-foreground">
          {note} Only an admin can connect it. Ask an admin to connect Zof here.
        </p>
      )}
    </SettingsItem>
  );
}

function ConnectWorkspace({ note }: { note: string }) {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const connect = async () => {
    setBusy(true);
    setFailed(null);
    const started = await startZofConnect();
    if (started.ok) {
      openZofConsole(started.consoleUrl);
      return;
    }
    setBusy(false);
    setFailed(started.code);
  };
  return (
    <>
      {failed ? (
        <p role="alert" className="text-sm text-muted-foreground">
          <SettingsOwner entry={entry} part="setupGuide">
            <ZofConnectFailure code={failed} />
          </SettingsOwner>
        </p>
      ) : (
        <p role="status" className="text-sm text-muted-foreground">
          {note}
        </p>
      )}
      <Button
        size="sm"
        disabled={busy}
        {...settingsControlProps(entry, "connect")}
        onClick={() => void connect()}
      >
        {entry.parts.connect}
      </Button>
    </>
  );
}
