import type { ReactNode } from "react";

import { CARD_SURFACE } from "@/components/ui/card";
import { cn } from "@/lib/utils";

interface SettingsGroupProps {
  title: string;
  children: ReactNode;
  className?: string;
  contentClassName?: string;
  testId?: string;
}

// Hairlines go between non-empty rows only, so an `empty:hidden` last row leaves no stray line.
export const SETTINGS_ROW_DIVIDERS =
  "[&>:not(:empty)~:not(:empty)]:border-t [&>:not(:empty)~:not(:empty)]:border-border";
// Hand-built rows get the SettingsRow padding, so every row in a group shares one geometry.
const ROWS = `${SETTINGS_ROW_DIVIDERS} [&>:not([data-slot=settings-row])]:px-(--density-row-x) [&>:not([data-slot=settings-row])]:py-(--density-row-y)`;

/** A quiet section heading above one filled card of hairline-divided rows. */
export function SettingsGroup({
  title,
  children,
  className,
  contentClassName,
  testId,
}: SettingsGroupProps) {
  return (
    <section className={cn("flex flex-col gap-2", className)} data-testid={testId}>
      <h2 className="px-1 text-meta font-medium text-muted-foreground">{title}</h2>
      <div
        data-slot="settings-group-card"
        className={cn(CARD_SURFACE, "overflow-hidden", ROWS, contentClassName)}
      >
        {children}
      </div>
    </section>
  );
}
