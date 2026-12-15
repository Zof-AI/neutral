import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Code2Icon,
  FlaskConicalIcon,
  GlobeIcon,
  LightbulbIcon,
  type LucideIcon,
  MonitorIcon,
  ShieldCheckIcon,
  SmartphoneIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { CARD_SURFACE, CardTile } from "@/components/ui/card";
import { useThirdEyeAdmin } from "@/hooks/useZofThirdEyeVariant";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { cn } from "@/lib/utils";
import { thirdEyeVariant } from "@/lib/zofThirdEye";
import {
  fetchZofStatus,
  fetchZofTestAvailability,
  setZofTestsHidden,
  useZofTestsHidden,
  ZOF_AVAILABILITY_QUERY_KEY,
  ZOF_STATUS_QUERY_KEY,
  ZOF_TESTS,
  type ZofConnected,
  type ZofStatus,
  type ZofTestKind,
  zofBadgeUrl,
  zofTestUrl,
} from "@/lib/zofTests";
import { ThirdEyeInviteCard } from "./ThirdEyeInviteCard";

const ICONS: Record<ZofTestKind, LucideIcon> = {
  website: GlobeIcon,
  mobile: SmartphoneIcon,
  desktop: MonitorIcon,
  security: ShieldCheckIcon,
  agent: FlaskConicalIcon,
  code: Code2Icon,
};

/** The @-menu's own "Zof · Not connected" card; mounted only once asked for. */
function ZofExplainer({ onClose }: { onClose: () => void }) {
  const info = useServerInfo();
  const isAdmin = useThirdEyeAdmin();
  const consoleEnabled = info !== "loading" && (info.enabled_connections ?? []).includes("zof");
  const variant = thirdEyeVariant(consoleEnabled ? "connection" : "server", isAdmin);
  return <ThirdEyeInviteCard variant={variant} onNotNow={onClose} context="workspace" />;
}

const PITCH = "Zof runs your app the way a customer would and shows the evidence.";

function summary(status: ZofStatus | undefined): string {
  switch (status?.state) {
    case "connected":
      return `Connected to ${status.companyName ?? "your Zof company"} · usage comes from your Zof credits.`;
    case "revoked":
      return "Zof was disconnected from this workspace. Connect it again to start.";
    case "expired":
      return "This workspace’s Zof connection expired. Connect it again to start.";
    case "not_configured":
    case "not_connected":
      return `${PITCH} Connect your company’s Zof account to start.`;
    default:
      return PITCH;
  }
}

/**
 * Whether Retry still has to wait for `retryAt` (ms since the epoch). The server reuses a
 * couldn't-check answer until then, so asking sooner would only get the same answer back.
 */
function useRetryWait(retryAt: number | null): boolean {
  const [waitedFor, setWaitedFor] = useState<number | null>(null);
  useEffect(() => {
    if (retryAt === null) return;
    const timer = setTimeout(() => setWaitedFor(retryAt), Math.max(0, retryAt - Date.now()));
    return () => clearTimeout(timer);
  }, [retryAt]);
  return retryAt !== null && waitedFor !== retryAt;
}

function clockTime(ms: number): string {
  return new Date(ms).toLocaleTimeString(undefined, {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** "See what Zof can test": on the home screen under the composer, and as the /tests page. */
export function ZofTestsSection({ placement }: { placement: "home" | "page" }) {
  const hidden = useZofTestsHidden();
  const [explainerOpen, setExplainerOpen] = useState(false);
  const {
    data: status,
    refetch: retryStatus,
    isFetching: checking,
    dataUpdatedAt: statusUpdatedAt,
  } = useQuery({
    queryKey: ZOF_STATUS_QUERY_KEY,
    queryFn: ({ signal }) => fetchZofStatus(signal),
    staleTime: 30_000,
    retry: false,
  });
  const connected: ZofConnected | null = status?.connected === true ? status : null;
  // Until Zof answers, and when it couldn't, the cards do nothing and no connect bar shows.
  const unknown = status === undefined || status.state === "couldnt_check";
  const canConnect = !connected && !unknown;
  const retryIn = status?.state === "couldnt_check" ? status.retryIn : undefined;
  const retryAt = retryIn ? statusUpdatedAt + retryIn * 1000 : null;
  const waitingToRetry = useRetryWait(retryAt);
  const consoleOrigin = connected?.consoleOrigin ?? null;
  const visible = !(placement === "home" && hidden);
  // Only a connected workspace with a console asks; self-hosted Neutral never calls Zof.
  const { data: availability, dataUpdatedAt } = useQuery({
    queryKey: ZOF_AVAILABILITY_QUERY_KEY,
    queryFn: ({ signal }) => fetchZofTestAvailability(signal),
    enabled: visible && consoleOrigin !== null,
    staleTime: 60_000,
    retry: false,
    refetchInterval: (query) => (query.state.data?.expiresIn ?? 0) * 1000 || false,
  });
  if (!visible) return null;
  // Badges older than the server's 60 s window are hidden until the refetch lands.
  const badges =
    availability && dataUpdatedAt + availability.expiresIn * 1000 > Date.now()
      ? availability.tests
      : {};
  const HeadingTag = placement === "page" ? "h1" : "h2";

  return (
    <section
      aria-labelledby="zof-tests-heading"
      className="@container flex w-full flex-col gap-3.5 text-left"
      data-testid={`zof-tests-${placement}`}
    >
      <div className="flex items-start justify-between gap-4">
        <div className="flex min-w-0 flex-col gap-1">
          <HeadingTag
            id="zof-tests-heading"
            className="flex items-center gap-2.5 text-[calc(var(--text-ui)+1px)] font-medium text-foreground"
          >
            <LightbulbIcon className="size-[18px] shrink-0 text-warning" aria-hidden="true" />
            See what Zof can test
          </HeadingTag>
          <p className="text-sm leading-normal text-muted-foreground">{summary(status)}</p>
        </div>
        {placement === "home" ? (
          <Button
            variant="ghost"
            className="min-h-11 shrink-0 text-sm font-normal text-muted-foreground"
            onClick={() => setZofTestsHidden(true)}
          >
            Hide
          </Button>
        ) : (
          hidden && (
            <Button
              variant="ghost"
              className="min-h-11 shrink-0 text-sm font-normal text-muted-foreground"
              onClick={() => setZofTestsHidden(false)}
            >
              Show on home
            </Button>
          )
        )}
      </div>
      {/* Columns follow the section's own width, so each description fits in two lines. */}
      <ul className="grid grid-cols-1 gap-4 @lg:grid-cols-2 @4xl:grid-cols-3">
        {ZOF_TESTS.map((test) => {
          const badge = consoleOrigin ? badges[test.kind] : undefined;
          const href =
            (consoleOrigin && zofBadgeUrl(badge?.link ?? null, consoleOrigin)) ||
            (connected ? zofTestUrl(test, consoleOrigin) : null);
          const Icon = ICONS[test.kind];
          const content = {
            icon: <Icon aria-hidden="true" />,
            title: test.title,
            description: test.description,
            badge: badge?.label,
            badgeTone: badge?.state === "ready" ? ("positive" as const) : ("neutral" as const),
          };
          return (
            <li key={test.kind} className="flex">
              {href ? (
                <CardTile
                  {...content}
                  pill="Open ↗"
                  href={href}
                  target="_blank"
                  rel="noopener noreferrer"
                />
              ) : connected || unknown ? (
                <CardTile {...content} />
              ) : (
                <CardTile {...content} pill="Try" onClick={() => setExplainerOpen(true)} />
              )}
            </li>
          );
        })}
      </ul>
      {status?.state === "couldnt_check" && (
        <div
          role="status"
          className={cn(
            CARD_SURFACE,
            "flex flex-wrap items-center justify-between gap-4 px-(--density-card-x) py-3",
          )}
        >
          <p className="text-sm text-muted-foreground">
            Couldn’t reach Zof right now. Neutral keeps working without Zof.
            {waitingToRetry && retryAt !== null && <> You can retry at {clockTime(retryAt)}.</>}
          </p>
          <Button
            variant="outline"
            className="min-h-11 rounded-full px-[18px]"
            disabled={checking || waitingToRetry}
            onClick={() => void retryStatus()}
          >
            {checking ? "Checking…" : "Retry"}
          </Button>
        </div>
      )}
      {canConnect && (
        <div
          className={cn(
            CARD_SURFACE,
            "flex flex-wrap items-center justify-between gap-4 px-(--density-card-x) py-3",
          )}
        >
          <p className="text-sm text-muted-foreground">
            Free to try. Bring your own model if you like. Neutral keeps working without Zof.
          </p>
          <Button
            className="min-h-11 rounded-full px-[18px] font-semibold"
            onClick={() => setExplainerOpen(true)}
          >
            Connect to Zof
          </Button>
        </div>
      )}
      {canConnect && explainerOpen && <ZofExplainer onClose={() => setExplainerOpen(false)} />}
    </section>
  );
}
