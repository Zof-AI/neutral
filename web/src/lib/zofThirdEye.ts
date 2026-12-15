import type { AnyBlock, BlockContext, ToolExecution } from "./blocks";
import type { ComposerSendOptions } from "./messageQueue";
import type { StoredReplyDraft } from "./replyDraft";
import { isSystemUserContent } from "./systemMessage";
import { getFileEditDiff } from "./toolEditDiff";

/** Why Zof can't take an @Zof turn: nothing set up on the server, or no personal connection. */
export type ThirdEyeSituation = "server" | "connection";

/** Which invite card Neutral shows in Zof's place. */
export type ThirdEyeVariant = "server" | "connect" | "member";

// The server's ADDRESS rule (zof_neutral/server/zof_workspace_answers.py), so the client
// never intercepts a message the server would not treat as addressed to Zof.
const ZOF_ADDRESS = /^\s*@zof(?=[\s,:!?]|$)/i;

export function addressesZof(text: string): boolean {
  return ZOF_ADDRESS.test(text);
}

/** What the server has told this viewer; null means not known (yet). */
export interface ThirdEyeFacts {
  /** `/v1/harnesses` lists `zof` only when the server's Zof service is configured. */
  zofListed: boolean | null;
  /** `enabled_connections` includes `zof` (personal Zof Console sign-in is offered). */
  consoleEnabled: boolean | null;
  /** This viewer's `/v1/connections/zof/status`. */
  personal: "connected" | "disconnected" | "disabled" | null;
  /** The room's `members.zof` (service or verification answers here); false without rooms. */
  roomZof: boolean | null;
}

/** Why Zof can't take the turn, or null to send as usual. Unknown never intercepts. */
export function thirdEyeSituation(facts: ThirdEyeFacts): ThirdEyeSituation | null {
  if (facts.zofListed !== false || facts.roomZof !== false || facts.consoleEnabled === null)
    return null;
  if (!facts.consoleEnabled) return "server";
  // A connected person can still get a private workspace answer without the service.
  return facts.personal === "disconnected" ? "connection" : null;
}

/** The card's actions; null while the viewer's admin role is still loading. */
export function thirdEyeVariant(
  situation: ThirdEyeSituation,
  isAdmin: boolean | null,
): ThirdEyeVariant | null {
  if (situation === "server") return "server";
  if (isAdmin === null) return null;
  return isAdmin ? "connect" : "member";
}

export type ComposerSend = (
  text: string,
  files?: File[],
  replyDraft?: StoredReplyDraft,
  options?: ComposerSendOptions,
) => void;

/** Wraps a send so an @Zof message Zof can't take becomes a local card, never an agent turn. */
export function zofThirdEyeSend(
  forward: ComposerSend,
  currentSituation: () => ThirdEyeSituation | null,
  invite: (text: string, situation: ThirdEyeSituation) => void,
): ComposerSend {
  return (text, files, replyDraft, options) => {
    // The server only takes a single text block as a direct question.
    const plain = !files?.length && !replyDraft;
    const situation = plain && addressesZof(text) ? currentSituation() : null;
    if (situation) {
      invite(text, situation);
      return;
    }
    forward(text, files, replyDraft, options);
  };
}

// Codex posts its end-of-turn working-tree diff as this tool (codex_native/forwarder.py).
const TURN_DIFF_TOOL = "turn_diff";

function executionChangesFiles(execution: ToolExecution, output: string | null): boolean {
  if (output === null) return false;
  if (execution.name === TURN_DIFF_TOOL) return output.trim() !== "";
  return (getFileEditDiff(execution.name, execution.arguments, output)?.files.length ?? 0) > 0;
}

// A local @Zof invite counts: the person already answered the nudge.
function isPersonTurn(block: AnyBlock): boolean {
  if (block.type === "zof_third_eye") return true;
  return block.type === "user_message" && !isSystemUserContent(block.content);
}

/** Whether the room's first file-changing agent reply belongs to its latest turn. */
export function firstFileChangeIsLatestTurn(blocks: readonly AnyBlock[]): boolean {
  // History keeps a call's output in its own tool_result block, paired by callId.
  const results = new Map<string, string>();
  for (const block of blocks) {
    if (block.type === "tool_result") results.set(block.callId, block.output);
  }
  const first = blocks.findIndex(
    (block) =>
      (block.type === "room_agent_changes" && block.changes.files.length > 0) ||
      (block.type === "tool_group" &&
        block.executions.some((execution) =>
          executionChangesFiles(
            execution,
            execution.output ?? results.get(execution.callId) ?? null,
          ),
        )),
  );
  if (first < 0) return false;
  return !blocks.slice(first + 1).some(isPersonTurn);
}

function blockKey(block: AnyBlock): string {
  return block.ctx.itemId ?? block.ctx.responseId;
}

/** The block a new local item follows: the transcript's last block, by its item or response. */
export function thirdEyeAnchor(blocks: readonly AnyBlock[]): string | null {
  const last = blocks.at(-1);
  return last ? blockKey(last) : null;
}

export interface ThirdEyePlacement {
  id: string;
  anchor: string | null;
}

function placementBlock(sessionId: string, inviteId: string): AnyBlock {
  const ctx: BlockContext = {
    agent: null,
    depth: 0,
    turn: 0,
    timestamp: 0,
    responseId: inviteId,
    itemId: inviteId,
  };
  return { type: "zof_third_eye", ctx, sessionId, inviteId };
}

/** Puts each invite right after the block that was last when it was made, so it keeps its time. */
export function withThirdEyeInvites(
  blocks: AnyBlock[],
  sessionId: string | null,
  invites: readonly ThirdEyePlacement[],
): AnyBlock[] {
  if (!sessionId || invites.length === 0) return blocks;
  const after = new Map<number, AnyBlock[]>();
  const trailing: AnyBlock[] = [];
  for (const invite of invites) {
    const index =
      invite.anchor === null ? -1 : blocks.findLastIndex((b) => blockKey(b) === invite.anchor);
    const block = placementBlock(sessionId, invite.id);
    if (index < 0) trailing.push(block);
    else after.set(index, [...(after.get(index) ?? []), block]);
  }
  const placed: AnyBlock[] = [];
  blocks.forEach((block, i) => placed.push(block, ...(after.get(i) ?? [])));
  return [...placed, ...trailing];
}

const NUDGE_KEY = "zof:third-eye-nudge-dismissed:";

export function isThirdEyeNudgeDismissed(sessionId: string): boolean {
  try {
    return window.localStorage.getItem(NUDGE_KEY + sessionId) === "1";
  } catch {
    return false;
  }
}

export function dismissThirdEyeNudge(sessionId: string): void {
  try {
    window.localStorage.setItem(NUDGE_KEY + sessionId, "1");
  } catch {
    // Storage can be disabled; the nudge still hides for this view.
  }
}

export const ZOF_SETTINGS_PATH = "/settings/integrations?tab=accounts";

// The repo's self-hosting guide; the web app does not serve docs/.
export const ZOF_SETUP_GUIDE_URL =
  "https://github.com/Zof-AI/zof-neutral/blob/main/docs/zof-setup.md";

export function adminConnectNote(settingsUrl: string): string {
  return `Could you connect Zof in Neutral so it can check our changes before we ship? It takes a minute: ${settingsUrl}`;
}
