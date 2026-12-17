import { memo, useEffect, useRef } from "react";
import { ZofMarkIcon } from "@/components/icons/ZofMarkIcon";
import { type EyeGeometry, useEyeTracking } from "@/components/useEyeTracking";

const ZOF_EYES: EyeGeometry = {
  viewBox: { width: 180, height: 180 },
  eyeCenters: [
    { cx: 96, cy: 58 },
    { cx: 134, cy: 58 },
  ],
  // Whites r=14, pupils r=7: 6 keeps a sliver of white at the rim.
  maxOffset: 6,
  pupilSelector: "g.zof-pupil",
};

const BLINK_EVERY_MS = 4000;
const BLINK_CLOSED_MS = 140;

/** The Zof mark whose eyes follow the pointer and caret, with a slow blink. */
export const ZofEyes = memo(function ZofEyes({ className }: { className?: string }) {
  const svgRef = useRef<SVGSVGElement>(null);
  useEyeTracking(svgRef, ZOF_EYES);

  useEffect(() => {
    const eyes = svgRef.current?.querySelector<SVGGElement>("g.zof-eyes");
    if (!eyes) return;
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
    // fill-box puts the origin at the eyes' own center so the blink closes in place.
    eyes.style.transformBox = "fill-box";
    eyes.style.transformOrigin = "center";
    eyes.style.transition = "transform 90ms ease-out";
    let reopen = 0;
    const blink = window.setInterval(() => {
      eyes.style.transform = "scaleY(0.1)";
      reopen = window.setTimeout(() => {
        eyes.style.transform = "scaleY(1)";
      }, BLINK_CLOSED_MS);
    }, BLINK_EVERY_MS);
    return () => {
      window.clearInterval(blink);
      window.clearTimeout(reopen);
    };
  }, []);

  return (
    <ZofMarkIcon
      ref={svgRef}
      className={className}
      role="img"
      aria-label="Zof"
      aria-hidden={false}
    />
  );
});
