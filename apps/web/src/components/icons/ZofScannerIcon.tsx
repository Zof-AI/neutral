import type { SVGProps } from "react";
import { cn } from "@/lib/utils";

// Zof's chat avatar: the two-bar mark with a visor slit on the top bar. The dot
// sweeps the slit only while `scanning`; index.css stops it under reduced motion.
export function ZofScannerIcon({
  scanning = false,
  className,
  ...props
}: SVGProps<SVGSVGElement> & { scanning?: boolean }) {
  return (
    <svg
      viewBox="0 0 180 180"
      aria-hidden="true"
      data-mascot="zof-scanner"
      data-scanning={scanning ? "true" : undefined}
      className={cn("text-foreground", className)}
      {...props}
    >
      <polygon points="18,35 162,35 162,82 55,82" fill="currentColor" />
      <polygon points="18,97 125,97 162,145 18,145" fill="currentColor" />
      <rect x="72" y="53" width="80" height="10" rx="5" className="fill-background" />
      <circle cx="112" cy="58" r="4" fill="currentColor" className="zof-scan-dot" />
    </svg>
  );
}
