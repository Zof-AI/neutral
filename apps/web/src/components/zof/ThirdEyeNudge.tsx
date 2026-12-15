import { X } from "lucide-react";
import { ZofMarkIcon } from "@/components/icons/ZofMarkIcon";

/** The once-per-room line under the first agent reply that changed files. */
export function ThirdEyeNudge({ onDismiss }: { onDismiss: () => void }) {
  return (
    <div className="flex items-center gap-2.5 border-t border-border pt-2.5">
      <ZofMarkIcon className="size-6 shrink-0" />
      <p className="text-sm text-muted-foreground">
        Want a third eye on this before you ship? Type{" "}
        <b className="font-semibold text-foreground">@Zof</b> to check it.
      </p>
      <button
        type="button"
        aria-label="Dismiss"
        onClick={onDismiss}
        className="ml-auto inline-flex size-11 shrink-0 items-center justify-center rounded-full text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
      >
        <X className="size-4" aria-hidden />
      </button>
    </div>
  );
}
