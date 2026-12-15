import { useEffect, useRef, useState } from "react";
import { BrandLogo } from "@/components/BrandLogo";
import { useHasOwnBrand, useLogoUrl } from "@/lib/branding";
import { useDictating } from "@/lib/dictationActivity";
import { Zip, type ZipHandle } from "./Zip";
import { playZipCue } from "./zipSound";
import { ZipSoundButton } from "./ZipSoundButton";

export const FALLS_ASLEEP_MS = 4 * 60_000;
const WAKING_MS = 1500;
const ACTIVITY = ["pointermove", "pointerdown", "keydown"] as const;

/** Awake until nobody has touched the page for a while, then asleep until someone does. */
function usePresence(): "here" | "away" | "back" {
  const [presence, setPresence] = useState<"here" | "away" | "back">("here");
  useEffect(() => {
    let timer = 0;
    let lastRestart = 0;
    const restart = () => {
      // Pointer moves come in floods; a second's accuracy is plenty.
      const now = performance.now();
      if (timer && now - lastRestart < 1000) return;
      lastRestart = now;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => setPresence("away"), FALLS_ASLEEP_MS);
      setPresence((before) => (before === "away" ? "back" : before));
    };
    restart();
    for (const type of ACTIVITY) window.addEventListener(type, restart, { passive: true });
    return () => {
      window.clearTimeout(timer);
      for (const type of ACTIVITY) window.removeEventListener(type, restart);
    };
  }, []);
  // Awake again once he has woken, so leaving another scene later doesn't wake him twice.
  useEffect(() => {
    if (presence !== "back") return;
    const timer = window.setTimeout(() => setPresence("here"), WAKING_MS);
    return () => window.clearTimeout(timer);
  }, [presence]);
  return presence;
}

function NewChatZip() {
  const zipRef = useRef<ZipHandle>(null);
  const presence = usePresence();
  const dictating = useDictating();
  const scene = dictating
    ? "listening"
    : presence === "away"
      ? "asleep"
      : presence === "back"
        ? "back"
        : "new-chat";
  return (
    <div className="relative shrink-0">
      <Zip
        ref={zipRef}
        scene={scene}
        size={104}
        label="Say hello"
        onTap={() => {
          zipRef.current?.play(["wave", "wink"]);
          playZipCue("tap");
        }}
      />
      <ZipSoundButton className="absolute -right-6 bottom-0" />
    </div>
  );
}

/** Zip above a new chat, or the operator's logo on a server with its own brand. */
export function NewChatMascot() {
  const hasOwnBrand = useHasOwnBrand();
  const hasLogo = useLogoUrl("main") !== null;
  if (hasOwnBrand && hasLogo) return <BrandLogo variant="eyes" className="h-14 w-auto shrink-0" />;
  return <NewChatZip />;
}
