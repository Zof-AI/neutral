import { useCallback, useEffect, useMemo, useSyncExternalStore } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useZofHarnessListed } from "@/lib/agentLabels";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCurrentIsAdmin, getIdentityStatus, subscribeIdentity } from "@/lib/identity";
import { fetchRoomMembers, roomMembersKey } from "@/lib/roomMembers";
import { isTempConvId } from "@/lib/tempConversationId";
import { subscribeZofConnectionChanged } from "@/lib/zofConnectionEvents";
import { zofWorkspaceStatus } from "@/lib/zofWorkspaceConnection";
import {
  type ComposerSend,
  thirdEyeAnchor,
  thirdEyeSituation,
  type ThirdEyeSituation,
  zofThirdEyeSend,
} from "@/lib/zofThirdEye";
import { useChatStore } from "@/store/chatStore";
import {
  addThirdEyeInvite,
  registerThirdEyeForward,
  showThirdEyeMenuInvite,
} from "@/store/zofThirdEyeStore";

const STATUS_KEY = ["zof-third-eye", "workspace-status"];

/** Why Zof can't take an @Zof turn here, or null (including unknown) to send it as usual. */
export function useZofThirdEyeSituation(sessionId: string | null): ThirdEyeSituation | null {
  const info = useServerInfo();
  // A failed /v1/info probe resolves to the fallback, whose empty lists are not the server's word.
  const known = info !== "loading" && info !== FALLBACK_SERVER_INFO && !isBootFallbackInfo(info);
  const consoleEnabled = known ? (info.enabled_connections ?? []).includes("zof") : null;
  const zofListed = useZofHarnessListed();
  // Only asked when it can change the answer, so ordinary rooms add no request.
  const askStatus = zofListed === false && consoleEnabled === true;
  const queryClient = useQueryClient();
  const { data: status } = useQuery({
    queryKey: STATUS_KEY,
    queryFn: ({ signal }) => zofWorkspaceStatus(signal),
    enabled: askStatus,
    staleTime: 30_000,
    retry: false,
  });
  useEffect(
    () =>
      subscribeZofConnectionChanged(
        () => void queryClient.invalidateQueries({ queryKey: STATUS_KEY }),
      ),
    [queryClient],
  );
  // Shares the header's members query. A 404 (no shared rooms) reads as null: nothing in the room
  // answers @Zof beyond the server-wide rule, so it counts as false.
  const { data: members, isSuccess: membersKnown } = useQuery({
    queryKey: roomMembersKey(sessionId ?? ""),
    queryFn: ({ signal }) => fetchRoomMembers(sessionId!, signal),
    enabled: !!sessionId,
    staleTime: 30_000,
    retry: 1,
  });
  return thirdEyeSituation({
    zofListed,
    consoleEnabled,
    personal: askStatus ? (status?.kind ?? null) : null,
    roomZof: membersKnown ? (members?.zof ?? false) : null,
  });
}

function adminRole(): "admin" | "member" | null {
  if (getIdentityStatus().kind !== "signedIn") return null;
  return getCurrentIsAdmin() ? "admin" : "member";
}

/** Whether the viewer is an admin; null until `/v1/me` has answered. */
export function useThirdEyeAdmin(): boolean | null {
  const role = useSyncExternalStore(subscribeIdentity, adminRole);
  return role === null ? null : role === "admin";
}

function roomOf(sessionId: string | null): string | null {
  return sessionId && !isTempConvId(sessionId) ? sessionId : null;
}

// Placed after the transcript's current last block, so it keeps its time.
function inviteAnchor(room: string): string | null {
  const chat = useChatStore.getState();
  return chat.conversationId === room ? thirdEyeAnchor(chat.blocks) : null;
}

/** Why Zof can't answer for the composer's "@" menu, and how to show its invite card. */
export function useZofMentionInvite(sessionId: string | null): {
  situation: ThirdEyeSituation | null;
  openInvite: (situation: ThirdEyeSituation) => void;
} {
  const room = roomOf(sessionId);
  const situation = useZofThirdEyeSituation(room);
  const openInvite = useCallback(
    (found: ThirdEyeSituation) => {
      if (room) showThirdEyeMenuInvite(room, found, inviteAnchor(room));
    },
    [room],
  );
  return { situation, openInvite };
}

/** The room's send, answering an @Zof message Zof can't take with a local invite card. */
export function useZofThirdEyeSend(forward: ComposerSend, sessionId: string | null): ComposerSend {
  const room = roomOf(sessionId);
  const situation = useZofThirdEyeSituation(room);
  useEffect(() => (room ? registerThirdEyeForward(room, forward) : undefined), [room, forward]);
  return useMemo(
    () =>
      zofThirdEyeSend(
        forward,
        () => (room ? situation : null),
        (text, found) => {
          if (room) addThirdEyeInvite(room, text, found, inviteAnchor(room));
        },
      ),
    [forward, room, situation],
  );
}
