import type { ComponentProps, ReactNode } from "react";

import { SettingsLabel } from "@/components/SettingsLabel";
import { cn } from "@/lib/utils";

/** Row padding from the density tokens; SettingsGroup applies it to rows built by hand too. */
export const SETTINGS_ROW_PADDING = "px-(--density-row-x) py-(--density-row-y)";

/** A second row inside one row's element: the same full-width hairline and gap as between rows. */
export const SETTINGS_SUBROW =
  "-mx-(--density-row-x) mt-(--density-row-y) border-t border-border px-(--density-row-x) pt-(--density-row-y)";

type SettingsRowProps = Omit<ComponentProps<"div">, "children"> & {
  label?: string;
  description?: ReactNode;
  labelId?: string;
  descriptionId?: string;
  control?: ReactNode;
  /** A custom layout in place of label and control, keeping the row geometry. */
  children?: ReactNode;
};

/** One settings row: label and description left, control right. */
export function SettingsRow({
  label,
  description,
  labelId,
  descriptionId,
  control,
  children,
  className,
  ...rest
}: SettingsRowProps) {
  const standard = label !== undefined;
  return (
    <div
      data-slot="settings-row"
      className={cn(
        SETTINGS_ROW_PADDING,
        standard && "flex items-center justify-between gap-4",
        className,
      )}
      {...rest}
    >
      {standard ? (
        <>
          <SettingsLabel
            label={label}
            labelId={labelId}
            descriptionId={descriptionId}
            description={description}
            className="flex-1"
          />
          <div className="shrink-0">{control}</div>
        </>
      ) : (
        children
      )}
    </div>
  );
}
