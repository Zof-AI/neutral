import { createContext, useContext, type ReactNode } from "react";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import type { TurnAgent } from "@/components/chat/agentTurns";
import { nativeSpecForRecordedAgent } from "@/components/chat/agentTurns";
import { ZofScannerIcon } from "@/components/icons/ZofScannerIcon";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import { withBasePath } from "@/lib/basePath";
import type { ReplySpeaker } from "@/lib/conversationItems";

const claudeLogo = { light: "/agent-logos/claude.png", dark: "/agent-logos/claude.png" };
const logos = {
  Codex: { light: "/agent-logos/codex.png", dark: "/agent-logos/codex-dark.png" },
  "Claude Code": claudeLogo,
  "Claude Agent SDK": claudeLogo,
  Zof: { light: "/zof-mark.png", dark: "/zof-mark-dark.png" },
} satisfies Record<ReplySpeaker, { light: string; dark: string }>;

/** The agent's mark as its replies show it, sized by ``className``. */
export function SpeakerMark({
  speaker,
  className,
  size = 32,
}: {
  speaker: ReplySpeaker;
  className?: string;
  size?: number;
}) {
  const theme = useResolvedThemeMode();
  return (
    <img
      src={withBasePath(logos[speaker][theme])}
      alt=""
      title={speaker}
      width={size}
      height={size}
      className={className}
    />
  );
}

const OTHER_AGENT_HUES = [
  "var(--agent-hue-1)",
  "var(--agent-hue-2)",
  "var(--agent-hue-3)",
  "var(--agent-hue-4)",
] as const;

/** FNV-1a, so the same agent name always lands on the same hue. */
function nameHash(name: string): number {
  let hash = 0x811c9dc5;
  for (let i = 0; i < name.length; i += 1) {
    hash ^= name.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

/** The agent's identity hue; Zof has none so green stays reserved for Passed, and other agents get a stable one of their own. */
export function speakerHue(speaker: ReplySpeaker | (string & {})): string | null {
  if (speaker === "Zof") return null;
  if (speaker === "Codex") return "var(--agent-codex)";
  if (speaker === "Claude Code" || speaker === "Claude Agent SDK") return "var(--agent-claude)";
  return OTHER_AGENT_HUES[nameHash(speaker) % OTHER_AGENT_HUES.length]!;
}

/** Logo, name and identity rule: the one header layout for replies and agent runs. */
function SpeakerHeaderRow({
  mark,
  name,
  hue,
  title,
  hidden = false,
}: {
  mark: ReactNode;
  name: string;
  hue: string | null;
  title?: string;
  hidden?: boolean;
}) {
  return (
    <div
      aria-hidden={hidden || undefined}
      title={title}
      className="mb-1.5 flex min-w-0 items-center gap-2"
    >
      {mark}
      <span className="min-w-0 truncate text-[12px] font-medium leading-4 text-muted-foreground">
        {name}
      </span>
      {hue && (
        <span
          data-testid="speaker-rule"
          className="h-px w-8 shrink-0"
          style={{ backgroundColor: hue }}
        />
      )}
    </div>
  );
}

/** Logo, name and identity rule above a reply; the enclosing group already names the speaker. */
export function ReplySpeakerHeader({
  speaker,
  working = false,
}: {
  speaker: ReplySpeaker;
  working?: boolean;
}) {
  return (
    <SpeakerHeaderRow
      hidden
      name={speaker}
      hue={speakerHue(speaker)}
      mark={
        speaker === "Zof" ? (
          <ZofScannerIcon scanning={working} className="size-5 shrink-0" />
        ) : (
          <SpeakerMark
            speaker={speaker}
            size={20}
            className="size-5 shrink-0 rounded object-contain"
          />
        )
      }
    />
  );
}

const RunHeadersContext = createContext(false);

/** Marks a transcript whose agent runs carry their own header, so replies don't repeat it. */
export function SpeakerHeadersByRun({ children }: { children: ReactNode }) {
  return <RunHeadersContext.Provider value>{children}</RunHeadersContext.Provider>;
}

/** A reply's speaker header, unless its agent's run header already names it. */
export function TextSpeakerHeader({
  speaker,
  working = false,
}: {
  speaker: ReplySpeaker;
  working?: boolean;
}) {
  const byRun = useContext(RunHeadersContext);
  if (byRun && nativeSpecForRecordedAgent(speaker) !== undefined) return null;
  return <ReplySpeakerHeader speaker={speaker} working={working} />;
}

/** Who wrote the run of turns below, opening with a divider when the agent changed. */
export function AgentTurnHeader({ agent, switched }: { agent: TurnAgent; switched: boolean }) {
  return (
    <div data-testid="agent-turn-header" className="min-w-0">
      {switched && (
        <div
          role="separator"
          className="mb-3 flex items-center gap-3 text-[11px] leading-4 text-muted-foreground"
        >
          <span aria-hidden="true" className="h-px flex-1 bg-border" />
          <span className="min-w-0 truncate">Switched to {agent.name}</span>
          <span aria-hidden="true" className="h-px flex-1 bg-border" />
        </div>
      )}
      <SpeakerHeaderRow
        name={agent.name}
        hue={agent.harnessName ? speakerHue(agent.harnessName) : null}
        title={agent.model ? `${agent.name} — ${agent.model}` : agent.name}
        mark={<ComposerAgentIcon agent={agent.icon} />}
      />
    </div>
  );
}
