import { useRef } from "react";
import { BrandLogo } from "@/components/BrandLogo";
import { useAppName, useLogoUrl } from "@/lib/branding";
import { Zip, type ZipHandle } from "./Zip";

// A server branded with one of our own names still shows our character, not a logo file.
const OUR_NAMES = new Set(["Zof", "Neutral", "Zof Neutral"]);

/** Zip above a new chat, or the operator's logo on a server with its own brand. */
export function NewChatMascot() {
  const zipRef = useRef<ZipHandle>(null);
  const appName = useAppName();
  const hasOwnBrand = useLogoUrl("main") !== null && !OUR_NAMES.has(appName);
  if (hasOwnBrand) return <BrandLogo variant="eyes" className="h-14 w-auto shrink-0" />;
  return (
    <Zip
      ref={zipRef}
      scene="new-chat"
      size={104}
      label="Say hello"
      onTap={() => zipRef.current?.play(["wave", "wink"])}
    />
  );
}
