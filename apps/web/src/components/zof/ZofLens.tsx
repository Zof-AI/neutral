import { memo, useEffect, useRef, useState } from "react";
import { type EyeGeometry, useEyeTracking } from "@/components/useEyeTracking";
import { cn } from "@/lib/utils";

const LENS_EYES: EyeGeometry = {
  viewBox: { width: 200, height: 200 },
  eyeCenters: [
    { cx: 84, cy: 88 },
    { cx: 116, cy: 88 },
  ],
  // The lens's inner rim is ~44 units out; 6 keeps both pupils well inside it.
  maxOffset: 6,
  pupilSelector: "g.lens-pupil",
};

const WAVE_MS = 1300;

function prefersReducedMotion(): boolean {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
}

/** Lens, the magnifying glass that introduces Zof: eyes follow the pointer, waves once on mount. */
export const ZofLens = memo(function ZofLens({ className }: { className?: string }) {
  const svgRef = useRef<SVGSVGElement>(null);
  useEyeTracking(svgRef, LENS_EYES);
  const [waving, setWaving] = useState(() => !prefersReducedMotion());
  // Only the first appearance waves.
  useEffect(() => {
    const stop = window.setTimeout(() => setWaving(false), WAVE_MS);
    return () => window.clearTimeout(stop);
  }, []);

  return (
    <svg
      ref={svgRef}
      viewBox="0 0 200 200"
      role="img"
      aria-label="Zof"
      className={cn("size-[76px] shrink-0 overflow-visible text-foreground", className)}
    >
      <path d="M134 124 L158 162" stroke="currentColor" strokeWidth="16" strokeLinecap="round" />
      <ellipse cx="164" cy="170" rx="13" ry="6" fill="currentColor" />
      <path
        d="M52 92 Q30 104 34 122"
        fill="none"
        stroke="currentColor"
        strokeWidth="10"
        strokeLinecap="round"
      />
      <circle cx="34" cy="124" r="8" fill="currentColor" />
      <g data-lens-arm="" data-waving={waving ? "true" : "false"}>
        <path
          d="M148 84 Q170 70 168 46"
          fill="none"
          stroke="currentColor"
          strokeWidth="10"
          strokeLinecap="round"
        />
        <circle cx="168" cy="40" r="8" fill="currentColor" />
      </g>
      <circle
        cx="100"
        cy="88"
        r="50"
        className="fill-card"
        stroke="currentColor"
        strokeWidth="12"
      />
      <g className="lens-pupil">
        <circle cx="84" cy="88" r="10" fill="currentColor" />
        <circle cx="87" cy="85" r="3" className="fill-card" />
      </g>
      <g className="lens-pupil">
        <circle cx="116" cy="88" r="10" fill="currentColor" />
        <circle cx="119" cy="85" r="3" className="fill-card" />
      </g>
      <path
        d="M92 110 q8 7 16 0"
        fill="none"
        stroke="currentColor"
        strokeWidth="5"
        strokeLinecap="round"
      />
    </svg>
  );
});
