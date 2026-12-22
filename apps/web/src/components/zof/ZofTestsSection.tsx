import { type ReactNode, useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowRightIcon,
  ArrowUpRightIcon,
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useThirdEyeAdmin } from "@/hooks/useZofThirdEyeVariant";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { thirdEyeVariant } from "@/lib/zofThirdEye";
import {
  fetchZofStatus,
  fetchZofTestAvailability,
  readZofConnectResult,
  readZofLinkResult,
  setZofTestsHidden,
  useZofTestsHidden,
  ZOF_AVAILABILITY_QUERY_KEY,
  ZOF_CONNECT_QUERY_KEY,
  ZOF_CONNECT_RESULT_PARAM,
  ZOF_LINK_RESULT_PARAM,
  ZOF_STATUS_QUERY_KEY,
  zofNeedsCredentialStore,
  ZOF_TESTS,
  type ZofConnected,
  type ZofConnectResult,
  type ZofLinkResult,
  type ZofStatus,
  type ZofTest,
  type ZofTestKind,
  zofBadgeUrl,
  zofTestUrl,
} from "@/lib/zofTests";
import type { ZofRunKind } from "@/lib/zofRuns";
import { ConnectToZof, LinkZofAccount, ZofConnectFailure } from "./ConnectToZof";
import { ZofRunLauncher } from "./ZofRun";

/** The cards Neutral can start: a website test is a routine run; the rest stay in the console. */
const RUNNABLE: Partial<Record<ZofTestKind, ZofRunKind>> = {
  website: "routine",
  desktop: "desktop",
  mobile: "mobile",
};
import { ZofConnectAction } from "./ThirdEyeInviteCard";

const ICONS: Record<ZofTestKind, LucideIcon> = {
  website: GlobeIcon,
  mobile: SmartphoneIcon,
  desktop: MonitorIcon,
  security: ShieldCheckIcon,
  agent: FlaskConicalIcon,
  code: Code2Icon,
};

/**
 * The one way to connect Zof here. Once this server reaches Zof, an admin connects in place;
 * before that, settings, the setup guide, or a note for an admin.
 */
function ConnectZof({ status }: { status: ZofStatus }) {
  const info = useServerInfo();
  const isAdmin = useThirdEyeAdmin();
  if (zofNeedsCredentialStore(status) && isAdmin)
    return (
      <p role="status" className="text-sm text-muted-foreground">
        <ZofConnectFailure code="credential_store_not_configured" />
      </p>
    );
  if (status.state !== "not_configured") return <ConnectToZof isAdmin={isAdmin} />;
  if (info === "loading") return null;
  const consoleEnabled = (info.enabled_connections ?? []).includes("zof");
  const variant = thirdEyeVariant(consoleEnabled ? "connection" : "server", isAdmin);
  return variant && <ZofConnectAction variant={variant} serverLabel="Connect Zof" />;
}

const cardTestId = (test: ZofTest) => `zof-test-${test.kind}`;
const cardSelector = (test: ZofTest) => `[data-testid="${cardTestId(test)}"]`;

/** What one test checks and the next step, over the card the person clicked. */
function TestDetails({
  test,
  nextStep,
  run,
  onClose,
}: {
  test: ZofTest;
  nextStep: ReactNode;
  /** Set when the person may start this test from here: linked, connected, and a kind Zof starts. */
  run?: ZofRunKind | null;
  onClose: () => void;
}) {
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        className="sm:max-w-md"
        // The card isn't a Radix trigger, so the dialog can't find its way back to it.
        onCloseAutoFocus={() => document.querySelector<HTMLElement>(cardSelector(test))?.focus()}
      >
        <DialogHeader>
          <DialogTitle>{test.title}</DialogTitle>
          <DialogDescription className="leading-relaxed">
            {test.details}{" "}
            {run
              ? "Run it here as yourself and watch it live."
              : "You run this test in the Zof console, not in Neutral."}
          </DialogDescription>
        </DialogHeader>
        {run && <ZofRunLauncher kind={run} />}
        {nextStep && <div className="flex flex-wrap gap-2">{nextStep}</div>}
      </DialogContent>
    </Dialog>
  );
}

const PITCH = "Zof runs your app the way a customer would and shows the evidence.";

function summary(status: ZofStatus | undefined): string {
  switch (status?.state) {
    case "connected":
      return `Connected to ${status.companyName ?? "your Zof company"} · usage comes from your Zof credits.`;
    case "revoked":
      return "Zof was disconnected from this workspace. Connect it again to use it.";
    case "expired":
      return "This workspace’s Zof connection expired. Connect it again to use it.";
    case "not_configured":
    case "not_connected":
      return `${PITCH} Connect your company’s Zof account to use it.`;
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

/** What the connect and link callbacks sent back, read once and dropped from the address. */
function useCallbackResults(): {
  connect: ZofConnectResult | null;
  link: ZofLinkResult | null;
} {
  const queryClient = useQueryClient();
  const [results] = useState(() => ({
    connect: readZofConnectResult(window.location.search),
    link: readZofLinkResult(window.location.search),
  }));
  useEffect(() => {
    if (results.connect === null && results.link === null) return;
    const url = new URL(window.location.href);
    url.searchParams.delete(ZOF_CONNECT_RESULT_PARAM);
    url.searchParams.delete(ZOF_LINK_RESULT_PARAM);
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
    void queryClient.invalidateQueries({ queryKey: ZOF_STATUS_QUERY_KEY });
    void queryClient.invalidateQueries({ queryKey: ZOF_CONNECT_QUERY_KEY });
    void queryClient.invalidateQueries({ queryKey: ZOF_AVAILABILITY_QUERY_KEY });
  }, [results, queryClient]);
  return results;
}

/** "See what Zof can test": on the home screen under the composer, and as the /tests page. */
/** Home's one line before this server has Zof set up; the cards stay on the Tests page. */
function ZofTestsTeaser() {
  return (
    <section
      aria-label="Zof tests"
      className="flex w-full items-center justify-between gap-4 text-left"
      data-testid="zof-tests-home"
    >
      <p className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 text-sm text-muted-foreground">
        <LightbulbIcon className="size-[18px] shrink-0 text-warning" aria-hidden="true" />
        <span>Zof can test your app like a real customer.</span>
        <Link
          to="/tests"
          className="inline-flex items-center gap-1 font-medium text-foreground underline-offset-4 hover:underline"
        >
          See Tests
          <ArrowRightIcon className="size-3.5" aria-hidden="true" />
        </Link>
      </p>
      <Button
        variant="ghost"
        className="min-h-11 shrink-0 text-sm font-normal text-muted-foreground"
        onClick={() => setZofTestsHidden(true)}
      >
        Hide
      </Button>
    </section>
  );
}

export function ZofTestsSection({ placement }: { placement: "home" | "page" }) {
  const hidden = useZofTestsHidden();
  const { connect: connectResult, link: linkResult } = useCallbackResults();
  const [openTest, setOpenTest] = useState<ZofTest | null>(null);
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
  // Until Zof answers, and when it couldn't, nothing offers to connect.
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
  // Until the server answers that Zof is set up here, home shows one line instead of six cards.
  if (placement === "home" && (status === undefined || status.state === "not_configured")) {
    return <ZofTestsTeaser />;
  }
  // Badges older than the server's 60 s window are hidden until the refetch lands.
  const badges =
    availability && dataUpdatedAt + availability.expiresIn * 1000 > Date.now()
      ? availability.tests
      : {};
  const consoleUrl = (test: ZofTest): string | null =>
    consoleOrigin &&
    (zofBadgeUrl(badges[test.kind]?.link ?? null, consoleOrigin) ??
      zofTestUrl(test, consoleOrigin));
  const openTestUrl = openTest && consoleUrl(openTest);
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
          const Icon = ICONS[test.kind];
          return (
            <li key={test.kind} className="flex">
              <CardTile
                icon={<Icon aria-hidden="true" />}
                title={test.title}
                description={test.description}
                badge={badge?.label}
                badgeTone={badge?.state === "ready" ? "positive" : "neutral"}
                pill="Learn more"
                onClick={() => setOpenTest(test)}
                data-testid={cardTestId(test)}
              />
            </li>
          );
        })}
      </ul>
      {connectResult && (
        <p role="status" className="text-sm text-muted-foreground">
          {connectResult === "connected" && connected
            ? "Zof is connected."
            : connectResult === "connected"
              ? "Zof approved the connection. Checking it…"
              : "Couldn’t connect to Zof. Nothing was connected. Try again."}
        </p>
      )}
      {linkResult === "couldnt_link" && (
        <p role="status" className="text-sm text-muted-foreground">
          Couldn’t link your Zof account. Nothing was linked. Try again.
        </p>
      )}
      {connected && availability?.actorStatus && (
        <LinkZofAccount actorStatus={availability.actorStatus} consoleOrigin={consoleOrigin} />
      )}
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
      {canConnect && status && (
        <div
          className={cn(
            CARD_SURFACE,
            "flex flex-wrap items-center justify-between gap-4 px-(--density-card-x) py-3",
          )}
        >
          <p className="text-sm text-muted-foreground">
            Free to try. Bring your own model if you like. Neutral keeps working without Zof.
          </p>
          <ConnectZof status={status} />
        </div>
      )}
      {openTest && (
        <TestDetails
          test={openTest}
          run={
            connected && availability?.actorStatus === "linked"
              ? (RUNNABLE[openTest.kind] ?? null)
              : null
          }
          onClose={() => setOpenTest(null)}
          nextStep={
            openTestUrl ? (
              <Button className="min-h-11 rounded-full px-4 text-sm font-medium" asChild>
                <a href={openTestUrl} target="_blank" rel="noopener noreferrer">
                  Open the Zof console
                  <ArrowUpRightIcon aria-hidden="true" />
                </a>
              </Button>
            ) : (
              canConnect && status && <ConnectZof status={status} />
            )
          }
        />
      )}
    </section>
  );
}
