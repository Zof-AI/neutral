import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { ZOF_SETUP_GUIDE_URL } from "@/lib/zofThirdEye";
import {
  SETTINGS_NO_TOOLTIP,
  useSettingsOwnership,
} from "@/pages/settings/search/settingsOwnership";
import {
  cancelZofConnect,
  fetchZofConnectPending,
  openZofConsole,
  startZofConnect,
  startZofLink,
  ZOF_CONNECT_QUERY_KEY,
} from "@/lib/zofTests";
import { ZofConnectAction } from "./ThirdEyeInviteCard";

// Pill look on a 44px touch target, as on the invite card.
const PILL = "min-h-11 rounded-full px-4 text-sm font-medium";

export function ZofConnectFailure({ code }: { code: string }) {
  // In Settings the guide link is its row's part, so search can find it.
  const owned = useSettingsOwnership();
  if (code === "forbidden") {
    return <>Only an admin can connect Zof.</>;
  }
  if (code === "credential_store_not_configured") {
    return (
      <>
        This server needs a credential store key before it can connect. Set{" "}
        <code>ZOF_NEUTRAL_CREDENTIAL_CIPHER</code> first.{" "}
        <a
          {...owned.control(SETTINGS_NO_TOOLTIP)}
          href={ZOF_SETUP_GUIDE_URL}
          target="_blank"
          rel="noopener noreferrer"
          className="underline underline-offset-2"
        >
          See the setup guide
        </a>
      </>
    );
  }
  if (code === "return_url_not_configured") {
    return (
      <>
        Set <code>ZOF_NEUTRAL_ACCOUNTS_BASE_URL</code> to this server’s https address, restart it,
        then try again.
      </>
    );
  }
  return <>Couldn’t connect to Zof. Try again.</>;
}

/** Connect this workspace through an admin's approval in the Zof console. */
export function ConnectToZof({ isAdmin }: { isAdmin: boolean | null }) {
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const { data: pending } = useQuery({
    queryKey: ZOF_CONNECT_QUERY_KEY,
    queryFn: ({ signal }) => fetchZofConnectPending(signal),
    enabled: isAdmin === true,
    staleTime: 30_000,
    retry: false,
  });
  if (isAdmin === null) return null;
  if (!isAdmin)
    return <ZofConnectAction variant="member" memberLabel="Ask an admin to connect Zof" />;

  if (pending) {
    const cancel = async () => {
      setBusy(true);
      await cancelZofConnect();
      queryClient.setQueryData(ZOF_CONNECT_QUERY_KEY, null);
      setBusy(false);
    };
    return (
      <div className="flex flex-wrap items-center gap-2">
        <p role="status" className="text-sm text-muted-foreground">
          Waiting for approval in Zof.
        </p>
        <Button className={PILL} asChild>
          <a href={pending.consoleUrl}>Open approval page</a>
        </Button>
        <Button variant="outline" className={PILL} disabled={busy} onClick={() => void cancel()}>
          Cancel
        </Button>
      </div>
    );
  }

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
    <div className="flex flex-wrap items-center gap-2">
      {failed && (
        <p role="alert" className="text-sm text-muted-foreground">
          <ZofConnectFailure code={failed} />
        </p>
      )}
      <Button className={PILL} disabled={busy} onClick={() => void connect()}>
        {busy ? "Connecting…" : "Connect to Zof"}
      </Button>
    </div>
  );
}

/** The viewer links their own Zof account, so the runs they start show as theirs. */
export function LinkZofAccount({
  actorStatus,
  consoleOrigin,
}: {
  actorStatus: "linked" | "not_linked";
  consoleOrigin: string | null;
}) {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  if (actorStatus === "linked") {
    return (
      <div className="flex flex-wrap items-center gap-2">
        <p className="text-sm text-muted-foreground">Your Zof account is linked.</p>
        {consoleOrigin && (
          // The Control Plane offers no unlink to Neutral; the console manages links.
          <Button variant="ghost" className={PILL} asChild>
            <a href={consoleOrigin} target="_blank" rel="noopener noreferrer">
              Manage in Zof
            </a>
          </Button>
        )}
      </div>
    );
  }
  const link = async () => {
    setBusy(true);
    setFailed(null);
    const started = await startZofLink();
    if (started.ok) {
      openZofConsole(started.consoleUrl);
      return;
    }
    setBusy(false);
    setFailed(started.code);
  };
  return (
    <div className="flex flex-wrap items-center gap-2">
      <p className="text-sm text-muted-foreground">
        {failed === "return_url_not_configured" ? (
          <ZofConnectFailure code={failed} />
        ) : failed ? (
          "Couldn’t link your Zof account. Try again."
        ) : (
          "Link your Zof account so the tests you start show as yours."
        )}
      </p>
      <Button variant="outline" className={PILL} disabled={busy} onClick={() => void link()}>
        {busy ? "Linking…" : "Link your Zof account"}
      </Button>
    </div>
  );
}
