import { useRef, type KeyboardEvent } from "react";
import { looserThan, type ToolRule } from "@/lib/connectorsApi";
import { cn } from "@/lib/utils";

const RULES: readonly ToolRule[] = ["allow", "ask", "block"];
const STEPS: Record<string, number | undefined> = {
  ArrowRight: 1,
  ArrowDown: 1,
  ArrowLeft: -1,
  ArrowUp: -1,
};
const TONE: Record<ToolRule, string> = {
  allow: "text-foreground",
  ask: "text-foreground",
  block: "text-destructive",
};

/** Allow · Ask · Block as one compact choice; with no value, nothing looks chosen. */
export function RuleChoice({
  label,
  value,
  askLabel = "Ask",
  limit = "allow",
  limitId,
  onChange,
}: {
  /** Names the group, such as the tool it is for. */
  label: string;
  value: ToolRule | null;
  askLabel?: "Ask" | "Ask first";
  /** The loosest rule this person may pick; looser ones show but can't be chosen. */
  limit?: ToolRule;
  /** The text that says why some choices are off. */
  limitId?: string;
  onChange: (rule: ToolRule) => void;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const off = (rule: ToolRule) => looserThan(rule, limit);
  const focusable =
    value === null || off(value) ? RULES.findIndex((rule) => !off(rule)) : RULES.indexOf(value);
  const className = (rule: ToolRule) =>
    cn(
      "h-7 rounded-md px-2.5 text-xs whitespace-nowrap text-muted-foreground transition-colors max-sm:h-9",
      "focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none disabled:opacity-50",
      rule === value
        ? cn("bg-background font-medium shadow-sm ring-1 ring-border", TONE[rule])
        : "hover:bg-background/60 hover:text-foreground",
    );
  const choose = (rule: ToolRule) => {
    if (rule !== value) onChange(rule);
  };
  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    const step = STEPS[event.key];
    if (!step) return;
    event.preventDefault();
    // Arrows only move focus: a rule takes effect at once, so it takes a press to change.
    let index = refs.current.indexOf(event.currentTarget);
    do index = (index + step + RULES.length) % RULES.length;
    while (off(RULES[index]!));
    refs.current[index]?.focus();
  };
  return (
    <div
      role="radiogroup"
      aria-label={label}
      aria-describedby={limitId}
      className="inline-flex shrink-0 gap-0.5 rounded-lg bg-muted p-0.5"
    >
      <button
        ref={(element) => {
          refs.current[0] = element;
        }}
        type="button"
        role="radio"
        data-settings-row-action="allow"
        aria-checked={value === "allow"}
        tabIndex={focusable === 0 ? 0 : -1}
        disabled={off("allow")}
        className={className("allow")}
        onClick={() => choose("allow")}
        onKeyDown={onKeyDown}
      >
        Allow
      </button>
      {askLabel === "Ask" ? (
        <button
          ref={(element) => {
            refs.current[1] = element;
          }}
          type="button"
          role="radio"
          data-settings-row-action="ask"
          aria-checked={value === "ask"}
          tabIndex={focusable === 1 ? 0 : -1}
          disabled={off("ask")}
          className={className("ask")}
          onClick={() => choose("ask")}
          onKeyDown={onKeyDown}
        >
          Ask
        </button>
      ) : (
        <button
          ref={(element) => {
            refs.current[1] = element;
          }}
          type="button"
          role="radio"
          data-settings-row-action="askFirst"
          aria-checked={value === "ask"}
          tabIndex={focusable === 1 ? 0 : -1}
          disabled={off("ask")}
          className={className("ask")}
          onClick={() => choose("ask")}
          onKeyDown={onKeyDown}
        >
          Ask first
        </button>
      )}
      <button
        ref={(element) => {
          refs.current[2] = element;
        }}
        type="button"
        role="radio"
        data-settings-row-action="block"
        aria-checked={value === "block"}
        tabIndex={focusable === 2 ? 0 : -1}
        disabled={off("block")}
        className={className("block")}
        onClick={() => choose("block")}
        onKeyDown={onKeyDown}
      >
        Block
      </button>
    </div>
  );
}
