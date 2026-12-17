import { Volume2Icon, VolumeXIcon } from "lucide-react";
import { useMascotSound, writeMascotSound } from "@/lib/mascotSoundPreference";
import { cn } from "@/lib/utils";

/** Turns the mascot's sounds off or on, beside the mascot. */
export function ZipSoundButton({ className }: { className?: string }) {
  const on = useMascotSound();
  const label = on ? "Turn sound off" : "Turn sound on";
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      className={cn(
        "flex size-7 items-center justify-center rounded-full text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring",
        className,
      )}
      onClick={() => writeMascotSound(!on)}
    >
      {on ? (
        <Volume2Icon className="size-3.5" aria-hidden="true" />
      ) : (
        <VolumeXIcon className="size-3.5" aria-hidden="true" />
      )}
    </button>
  );
}
