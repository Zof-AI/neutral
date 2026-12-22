import { useScopedConversationId } from "@/components/chat/conversationScope";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { useSession } from "@/hooks/useSession";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { integrationsPath } from "@/lib/integrationsPaths";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

const LINK_CLASS = "underline underline-offset-2 hover:no-underline";

/**
 * How this person gets Claude Code a key: their own, where the server takes one, or the
 * server's. Only admins see the server setting, since nobody else can change it.
 */
export function ClaudeKeyAdvice({
  onOpenSettings,
  then = "",
  isOwner = true,
}: {
  /** Opens the page where a key is added, for a screen that isn't in the main window. */
  onOpenSettings?: () => void;
  /** What to do afterwards, e.g. `", then start a new session"`. */
  then?: string;
  /** A session runs on its owner's key, so anyone else's own key would not help. */
  isOwner?: boolean;
}) {
  const info = useServerInfo();
  const isAdmin = useIsAdmin();
  const ownKeys = info !== "loading" && info.enabled_connections?.includes("claude") === true;
  const setting = <code className="font-mono">sandbox.claude</code>;
  if (!ownKeys) {
    return isAdmin ? (
      <>
        Set one for everyone with {setting} in the server config{then}.
      </>
    ) : (
      <>Ask your admin to set one for this server{then}.</>
    );
  }
  if (!isOwner) {
    return (
      <>
        This session&apos;s owner needs to add a Claude key{then}.
        {isAdmin && <> Or set one for everyone with {setting} in the server config.</>}
      </>
    );
  }
  return (
    <>
      {onOpenSettings ? (
        <button type="button" className={LINK_CLASS} onClick={onOpenSettings}>
          Add your key in Settings
        </button>
      ) : (
        <Link to={integrationsPath("accounts")} className={cn(LINK_CLASS, "text-foreground")}>
          Add your key in Settings
        </Link>
      )}
      {then}.{" "}
      {isAdmin ? (
        <>Or set one for everyone with {setting} in the server config.</>
      ) : (
        "Or ask your admin to set one for everyone."
      )}
    </>
  );
}

/** The advice for a session that already failed, worded for whether the viewer owns it. */
export function SessionClaudeKeyAdvice() {
  const { session } = useSession(useScopedConversationId());
  return (
    <ClaudeKeyAdvice
      then=", then start a new session"
      isOwner={isOwnerLevel(session?.permissionLevel ?? null)}
    />
  );
}
