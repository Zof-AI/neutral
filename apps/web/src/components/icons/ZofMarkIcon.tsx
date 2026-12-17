import { forwardRef, type SVGProps } from "react";
import { cn } from "@/lib/utils";

// Zof's two-bar mark with two eyes on the top bar. The bars and pupils take
// currentColor (foreground by default) and the whites take the background
// token, so the mark follows the theme. `g.zof-eyes` is the blink group and
// each `g.zof-pupil` is what ZofEyes slides toward the pointer.
export const ZofMarkIcon = forwardRef<SVGSVGElement, SVGProps<SVGSVGElement>>(function ZofMarkIcon(
  { className, ...props },
  ref,
) {
  return (
    <svg
      ref={ref}
      viewBox="0 0 180 180"
      aria-hidden="true"
      data-mascot="zof"
      className={cn("text-foreground", className)}
      {...props}
    >
      <polygon points="18,35 162,35 162,82 55,82" fill="currentColor" />
      <polygon points="18,97 125,97 162,145 18,145" fill="currentColor" />
      <g className="zof-eyes">
        <circle cx="96" cy="58" r="14" className="fill-background" />
        <circle cx="134" cy="58" r="14" className="fill-background" />
        <g className="zof-pupil">
          <circle cx="96" cy="58" r="7" fill="currentColor" />
        </g>
        <g className="zof-pupil">
          <circle cx="134" cy="58" r="7" fill="currentColor" />
        </g>
      </g>
    </svg>
  );
});
