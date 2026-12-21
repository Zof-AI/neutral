import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { ZOF_SETUP_GUIDE_URL } from "@/lib/zofThirdEye";
import {
  cancelZofConnect,
  fetchZofConnectPending,
  openZofConsole,
  startZofConnect,
  ZOF_CONNECT_QUERY_KEY,
} from "@/lib/zofTests";
import { ZofConnectAction } from "./ThirdEyeInviteCard";

// Pill look on a 44px touch target, as on the invite card.
const PILL = "min-h-11 rounded-full px-4 text-sm font-medium";

function Failure({ code }: { code: string }) {
  if (code === "forbidden") {
    return <>Only an admin can connect Zof.</>;
  }
  if (code === "credential_store_not_configured") {
    return (
      <>
        This server needs a credential store key before it can connect.{" "}
        <a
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
          <Failure code={failed} />
        </p>
      )}
      <Button className={PILL} disabled={busy} onClick={() => void connect()}>
        {busy ? "Connecting…" : "Connect to Zof"}
      </Button>
    </div>
  );
}
