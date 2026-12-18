import { cn } from "@/lib/utils";

/** Zip's head as a flat mark, for sizes too small for the artwork. Its eyes move only while `scanning`. */
export function ZipHead({
  scanning = false,
  className,
}: {
  scanning?: boolean;
  className?: string;
}) {
  return (
    <svg
      viewBox="40 90 1110 790"
      aria-hidden="true"
      data-mascot="zip-head"
      data-scanning={scanning ? "true" : undefined}
      className={cn("zip-mark", className)}
    >
      <path className="zip-mark-slot" d="M350 440H1060L840 580 210 620Z" />
      <path className="zip-mark-slab" d="M75 275 1030 128 1076 372 352 458Z" />
      <path className="zip-mark-slab" d="M192 625 868 560 1116 735 206 842Z" />
      <g className="zip-mark-eyes">
        <rect x="486" y="432" width="112" height="176" rx="56" />
        <rect x="712" y="408" width="112" height="176" rx="56" />
      </g>
    </svg>
  );
}
