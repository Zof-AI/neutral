import { create } from "zustand";
import type { ComposerSend, ThirdEyeSituation } from "@/lib/zofThirdEye";

/** An @Zof message kept out of the agent's turn, shown with the card Neutral answered with. */
export interface ThirdEyeInvite {
  id: string;
  text: string;
  situation: ThirdEyeSituation;
  collapsed: boolean;
  /** The transcript block that was last when it was sent, so it keeps its place in time. */
  anchor: string | null;
}

// Local to this tab on purpose: the message was never sent, so the room's history doesn't hold it.
export const useZofThirdEyeStore = create<{ invites: Record<string, ThirdEyeInvite[]> }>(() => ({
  invites: {},
}));

// Each open room's usual send path, so an invite can still go to the agent.
const forwarders = new Map<string, ComposerSend>();

let nextInvite = 0;

export function addThirdEyeInvite(
  sessionId: string,
  text: string,
  situation: ThirdEyeSituation,
  anchor: string | null = null,
): void {
  const invite = { id: `third-eye-${++nextInvite}`, text, situation, collapsed: false, anchor };
  useZofThirdEyeStore.setState(({ invites }) => ({
    invites: { ...invites, [sessionId]: [...(invites[sessionId] ?? []), invite] },
  }));
}

/** Zof's card from the "@" menu: one per situation, re-shown if it was put away with Not now. */
export function showThirdEyeMenuInvite(
  sessionId: string,
  situation: ThirdEyeSituation,
  anchor: string | null = null,
): void {
  const open = useZofThirdEyeStore
    .getState()
    .invites[sessionId]?.find((invite) => invite.text === "" && invite.situation === situation);
  if (!open) {
    addThirdEyeInvite(sessionId, "", situation, anchor);
    return;
  }
  updateInvites(sessionId, (invites) =>
    invites.map((invite) => (invite.id === open.id ? { ...invite, collapsed: false } : invite)),
  );
}

function updateInvites(
  sessionId: string,
  change: (invites: ThirdEyeInvite[]) => ThirdEyeInvite[],
): void {
  useZofThirdEyeStore.setState(({ invites }) => ({
    invites: { ...invites, [sessionId]: change(invites[sessionId] ?? []) },
  }));
}

export function collapseThirdEyeInvite(sessionId: string, id: string): void {
  updateInvites(sessionId, (invites) =>
    invites.map((invite) => (invite.id === id ? { ...invite, collapsed: true } : invite)),
  );
}

export function registerThirdEyeForward(sessionId: string, forward: ComposerSend): () => void {
  forwarders.set(sessionId, forward);
  return () => {
    if (forwarders.get(sessionId) === forward) forwarders.delete(sessionId);
  };
}

/** Sends the invite's message through the room's usual path, replacing the card with it. */
export function sendThirdEyeInviteToAgent(sessionId: string, id: string): void {
  const forward = forwarders.get(sessionId);
  const invite = useZofThirdEyeStore.getState().invites[sessionId]?.find((item) => item.id === id);
  if (!forward || !invite) return;
  updateInvites(sessionId, (invites) => invites.filter((item) => item.id !== id));
  forward(invite.text);
}
