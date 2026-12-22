import { useState } from "react";
import { Button } from "@/components/ui/button";
import { CARD_SURFACE } from "@/components/ui/card";
import { cn } from "@/lib/utils";
import { withBasePath } from "@/lib/basePath";
import { copyText } from "@/lib/clipboard";
import {
  adminConnectNote,
  type ThirdEyeVariant,
  ZOF_SETTINGS_PATH,
  ZOF_SETUP_GUIDE_URL,
} from "@/lib/zofThirdEye";
import { Zip } from "@/components/zip/Zip";

const NOT_CONNECTED = {
  room: "Zof isn’t connected in this room yet.",
  workspace: "Zof isn’t connected to this workspace yet.",
} as const;

const FOOT: Record<ThirdEyeVariant, string> = {
  server: "For self-hosted Neutral: a two-step guide for whoever runs this server.",
  connect: "Takes a minute: you approve it in your Zof Console.",
  member: "Copies a short note with a link your admin can open.",
};

// Pill look on a 44px touch target.
const PILL = "min-h-11 rounded-full px-4 text-sm font-medium";

function AskAnAdmin({ label = "Ask an admin to connect" }: { label?: string }) {
  const [state, setState] = useState<"idle" | "copied" | { failed: string }>("idle");
  const ask = async () => {
    const url = new URL(withBasePath(ZOF_SETTINGS_PATH), window.location.origin).href;
    const note = adminConnectNote(url);
    try {
      await copyText(note);
      setState("copied");
    } catch {
      setState({ failed: note });
    }
  };
  return (
    <>
      <Button className={PILL} onClick={() => void ask()}>
        {state === "copied" ? "Copied" : label}
      </Button>
      {typeof state === "object" && (
        <div className="flex w-full flex-col gap-1.5">
          <p role="status" className="text-xs text-muted-foreground">
            Couldn’t copy. Copy this note and send it to your admin:
          </p>
          <textarea
            readOnly
            aria-label="Note for your admin"
            value={state.failed}
            rows={3}
            onFocus={(event) => event.currentTarget.select()}
            className="w-full resize-none rounded-md border border-border bg-background p-2 text-xs text-foreground"
          />
        </div>
      )}
    </>
  );
}

/** The step that connects Zof for this viewer; `serverLabel` names it when the server needs setup. */
export function ZofConnectAction({
  variant,
  serverLabel = "Set up Zof",
  memberLabel,
}: {
  variant: ThirdEyeVariant;
  serverLabel?: string;
  memberLabel?: string;
}) {
  if (variant === "member") return <AskAnAdmin label={memberLabel} />;
  const external = variant === "server";
  return (
    <Button className={PILL} asChild>
      <a
        href={external ? ZOF_SETUP_GUIDE_URL : withBasePath(ZOF_SETTINGS_PATH)}
        {...(external && { target: "_blank", rel: "noopener noreferrer" })}
      >
        {external ? serverLabel : "Connect Zof"}
      </a>
    </Button>
  );
}

/** Neutral's answer in Zof's place when an @Zof message can't reach Zof yet. */
export function ThirdEyeInviteCard({
  variant,
  collapsed = false,
  onNotNow,
  onSendAnyway,
  context = "room",
}: {
  /** null while the viewer's admin role loads: the card shows no actions yet. */
  variant: ThirdEyeVariant | null;
  collapsed?: boolean;
  onNotNow: () => void;
  /** Sends the original message through the usual path, so it is never a dead end. */
  onSendAnyway?: () => void;
  /** Where the card shows: in a room, or outside any room (the home Tests section). */
  context?: "room" | "workspace";
}) {
  if (collapsed) {
    return <p className="text-sm text-muted-foreground">{NOT_CONNECTED[context]}</p>;
  }
  return (
    <section
      aria-label="Zof"
      className={cn(
        CARD_SURFACE,
        "flex max-w-md flex-col gap-3 px-(--density-card-x) py-(--density-card-y)",
      )}
    >
      <div className="flex items-center gap-3">
        <Zip scene="connect" size={76} pointAngle={90} />
        <h3 className="text-[calc(var(--text-ui)+1px)] font-medium">
          Add a third eye before you ship
        </h3>
      </div>
      <p className="text-ui leading-[1.45] text-muted-foreground">
        Your agents built it. Zof runs the change and checks it really works, with the evidence to
        show for it. {NOT_CONNECTED[context]}
      </p>
      {variant && (
        <>
          <div className="flex flex-wrap gap-2">
            <ZofConnectAction variant={variant} />
            <Button variant="outline" className={PILL} onClick={onNotNow}>
              Not now
            </Button>
          </div>
          <p className="text-meta leading-normal text-muted-foreground">{FOOT[variant]}</p>
          {onSendAnyway && (
            <Button
              variant="link"
              className="min-h-11 self-start px-0 text-xs text-muted-foreground"
              onClick={onSendAnyway}
            >
              Send to the agent instead
            </Button>
          )}
        </>
      )}
    </section>
  );
}
