import type { ChangeEvent } from "react";
import { TOOL_RULES, type ToolRule } from "@/lib/connectorsApi";
import { cn } from "@/lib/utils";

const LABELS: Record<ToolRule, string> = { allow: "Allow", ask: "Ask", block: "Block" };

function RuleOptions({
  value,
  placeholder,
  allowed,
}: {
  value: ToolRule | null;
  placeholder: string;
  allowed: (rule: ToolRule) => boolean;
}) {
  return (
    <>
      {value === null && (
        <option value="" disabled>
          {placeholder}
        </option>
      )}
      {TOOL_RULES.map((rule) => (
        <option key={rule} value={rule} disabled={!allowed(rule)}>
          {LABELS[rule]}
        </option>
      ))}
    </>
  );
}

function anyRule(): boolean {
  return true;
}

/** One tool's allow / ask / block choice; options a caller may not pick stay visible but disabled. */
export function ToolRuleSelect({
  label,
  field,
  value,
  placeholder,
  allowed = anyRule,
  disabled,
  onChange,
}: {
  label: string;
  /** The Settings catalog's name for this field: the workspace rule or the member's own. */
  field: "workspaceRule" | "myRule";
  value: ToolRule | null;
  /** Shown while no rule is set, so a missing rule never looks like a choice. */
  placeholder: string;
  allowed?: (rule: ToolRule) => boolean;
  disabled?: boolean;
  onChange: (rule: ToolRule) => void;
}) {
  const className = cn(
    "h-8 rounded-md border border-input bg-background px-2 text-sm",
    "focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none",
    "disabled:cursor-not-allowed disabled:opacity-50",
    value === null && "text-amber-600 dark:text-amber-500",
  );
  const change = (e: ChangeEvent<HTMLSelectElement>) => {
    const next = TOOL_RULES.find((rule) => rule === e.target.value);
    if (next && allowed(next)) onChange(next);
  };
  return field === "workspaceRule" ? (
    <select
      aria-label={label}
      data-settings-row-field="workspaceRule"
      className={className}
      value={value ?? ""}
      disabled={disabled}
      onChange={change}
    >
      <RuleOptions value={value} placeholder={placeholder} allowed={allowed} />
    </select>
  ) : (
    <select
      aria-label={label}
      data-settings-row-field="myRule"
      className={className}
      value={value ?? ""}
      disabled={disabled}
      onChange={change}
    >
      <RuleOptions value={value} placeholder={placeholder} allowed={allowed} />
    </select>
  );
}
