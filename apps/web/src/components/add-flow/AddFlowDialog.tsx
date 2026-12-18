import {
  createContext,
  useContext,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import {
  SETTINGS_NO_TOOLTIP,
  useSettingsOverlayParts,
} from "@/pages/settings/search/settingsOwnership";

/** The panel every connector dialog uses: centred on desktop, a full-screen sheet on phones. */
export const DIALOG_SHELL =
  "flex max-h-[85vh] flex-col max-sm:inset-0 max-sm:top-0 max-sm:left-0 max-sm:h-full max-sm:max-h-none max-sm:w-full max-sm:max-w-none max-sm:translate-x-0 max-sm:translate-y-0 max-sm:rounded-none";

export interface AddFlowItem {
  name: string;
  /** A second line, such as a tool's title. */
  detail?: string;
  /** A short tag at the end of the row, such as a tool's starting rule. */
  tag?: string;
}

export interface AddFlowGroup {
  label: string;
  items: readonly AddFlowItem[];
}

/** What a test found, in plain words. */
export interface AddFlowSummary {
  heading: string;
  description?: string;
  facts: readonly { label: string; value: string }[];
  groups: readonly AddFlowGroup[];
  /** Shown when no group has items. */
  empty?: string;
  note?: string;
}

/** What Add leaves on screen when one more step is needed, such as signing in. */
export interface AddFlowDone {
  message: string;
  action?: { label: string; run: () => Promise<void> };
}

interface AddFlowDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  help: string;
  /** The form's fields, usually `AddFlowField`s. */
  children?: ReactNode;
  /** Whether the fields hold valid values; Test and Add wait for it. */
  valid?: boolean;
  /** Changes whenever a field does, so a test of older values no longer counts. */
  values?: string;
  /** Runs the Test step; with none, Add needs only valid fields. */
  check?: () => Promise<AddFlowSummary>;
  /** Shown from the start, for a flow with nothing to test. */
  summary?: AddFlowSummary;
  /** Saves; returns what to show next, or nothing to close. */
  onAdd: () => Promise<AddFlowDone | void>;
  errorText: (error: unknown) => string;
  /** What the last button says; "Add" unless the flow saves something that already exists. */
  save?: { label: string; busy: string };
}

const ShowErrors = createContext(false);

/** A labelled field whose message shows once it was left or the user tried to go on. */
export function AddFlowField({
  label,
  hint,
  error,
  children,
}: {
  label: string;
  hint?: string;
  /** Why the value is not valid yet; undefined when it is. */
  error?: string;
  children: (props: {
    id: string;
    "aria-invalid"?: true;
    "aria-describedby"?: string;
  }) => ReactNode;
}) {
  const id = useId();
  const attempted = useContext(ShowErrors);
  const [left, setLeft] = useState(false);
  const shown = error !== undefined && (left || attempted);
  const described = [hint && `${id}-hint`, shown && `${id}-error`].filter(Boolean).join(" ");
  return (
    <div className="space-y-1.5" onBlur={() => setLeft(true)}>
      <label htmlFor={id} className="text-sm font-medium">
        {label}
      </label>
      {children({
        id,
        "aria-invalid": shown ? true : undefined,
        "aria-describedby": described || undefined,
      })}
      {hint && (
        <p id={`${id}-hint`} className="text-xs text-muted-foreground">
          {hint}
        </p>
      )}
      {shown && (
        <p id={`${id}-error`} className="text-xs text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}

function Summary({ summary }: { summary: AddFlowSummary }) {
  const listed = summary.groups.filter((group) => group.items.length > 0);
  return (
    <section
      aria-label="What was found"
      className="space-y-2 rounded-md border border-border p-3 text-sm"
    >
      <div className="space-y-1">
        <p className="font-medium break-words">{summary.heading}</p>
        {summary.description && (
          <p className="text-xs text-muted-foreground">{summary.description}</p>
        )}
      </div>
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
        {summary.facts.map((fact) => (
          <div key={fact.label} className="contents">
            <dt className="text-muted-foreground">{fact.label}</dt>
            <dd className="break-words">{fact.value}</dd>
          </div>
        ))}
      </dl>
      {listed.map((group) => (
        <div key={group.label} className="space-y-1">
          <h3 className="text-xs font-medium text-muted-foreground">
            {group.label} · {group.items.length}
          </h3>
          <ul className="divide-y divide-border rounded-md border border-border">
            {group.items.map((item) => (
              <li key={item.name} className="flex items-start justify-between gap-2 px-2 py-1.5">
                <div className="min-w-0">
                  <p className="font-mono text-xs break-all">{item.name}</p>
                  {item.detail && (
                    <p className="text-xs text-muted-foreground break-words">{item.detail}</p>
                  )}
                </div>
                {item.tag && (
                  <Badge variant="outline" className="shrink-0">
                    {item.tag}
                  </Badge>
                )}
              </li>
            ))}
          </ul>
        </div>
      ))}
      {listed.length === 0 && summary.empty && (
        <p className="text-xs text-muted-foreground">{summary.empty}</p>
      )}
      {summary.note && <p className="text-xs text-muted-foreground">{summary.note}</p>}
    </section>
  );
}

const ADD_WORDS = { label: "Add", busy: "Adding…" };

type Phase = "idle" | "checking" | "adding";

function AddFlowBody({
  onOpenChange,
  title,
  help,
  children,
  valid = true,
  values = "",
  check,
  summary,
  onAdd,
  errorText,
  save = ADD_WORDS,
}: Omit<AddFlowDialogProps, "open">) {
  // Under a Settings overlay owner, its "test", "save" and "next" parts name these buttons.
  const parts = useSettingsOverlayParts();
  const [phase, setPhase] = useState<Phase>("idle");
  const [checked, setChecked] = useState<{ values: string; summary: AddFlowSummary } | null>(null);
  // An error belongs to the values it was raised for; editing clears it.
  const [failure, setFailure] = useState<{ values: string; error: unknown } | null>(null);
  const [attempted, setAttempted] = useState(false);
  const [done, setDone] = useState<AddFlowDone | null>(null);
  const latest = useRef(values);
  latest.current = values;

  const current = checked?.values === values ? checked.summary : null;
  const ready = valid && (check === undefined || current !== null);
  const error = failure?.values === values ? failure.error : null;
  const shown = current ?? summary ?? null;

  async function runCheck() {
    if (!check || phase !== "idle") return;
    if (!valid) {
      setAttempted(true);
      return;
    }
    const asked = values;
    setPhase("checking");
    setFailure(null);
    setChecked(null);
    try {
      const found = await check();
      if (latest.current === asked) setChecked({ values: asked, summary: found });
    } catch (e) {
      setFailure({ values: asked, error: e });
    } finally {
      setPhase("idle");
    }
  }

  async function runAdd() {
    if (phase !== "idle") return;
    if (!ready) {
      setAttempted(true);
      return;
    }
    setPhase("adding");
    setFailure(null);
    try {
      const next = await onAdd();
      if (next) setDone(next);
      else onOpenChange(false);
    } catch (e) {
      setFailure({ values, error: e });
    } finally {
      setPhase("idle");
    }
  }

  // Enter in a field moves the flow on: test first, then add.
  function onKeyDown(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
    if (!(event.target instanceof HTMLInputElement)) return;
    event.preventDefault();
    if (check && !current) void runCheck();
    else void runAdd();
  }

  if (done) {
    const action = done.action;
    return (
      <>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{help}</DialogDescription>
        </DialogHeader>
        <p role="status" className="text-sm">
          {done.message}
        </p>
        {error !== null && (
          <p role="alert" className="text-sm text-destructive">
            {errorText(error)}
          </p>
        )}
        <DialogFooter className="mx-0 mb-0 flex-row justify-end bg-transparent p-0">
          <Button
            size="sm"
            variant="ghost"
            data-settings-dialog-action="Done"
            onClick={() => onOpenChange(false)}
          >
            Done
          </Button>
          {action && (
            <Button
              size="sm"
              variant="secondary"
              {...parts.control("next", { ...SETTINGS_NO_TOOLTIP, outside: {} })}
              disabled={phase !== "idle"}
              onClick={() => {
                setPhase("adding");
                setFailure(null);
                action
                  .run()
                  .catch((e: unknown) => setFailure({ values, error: e }))
                  .finally(() => setPhase("idle"));
              }}
            >
              {action.label}
            </Button>
          )}
        </DialogFooter>
      </>
    );
  }

  const checking = phase === "checking";
  const adding = phase === "adding";
  // The next step leads: Test until a test passes, then Add.
  const addLeads = check === undefined || current !== null;
  return (
    <form
      noValidate
      className="flex min-h-0 flex-1 flex-col gap-4"
      onKeyDown={onKeyDown}
      onSubmit={(event) => event.preventDefault()}
    >
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        <DialogDescription>{help}</DialogDescription>
      </DialogHeader>
      <div data-add-flow-body className="-mx-1 min-h-0 flex-1 space-y-4 overflow-y-auto px-1">
        {children && (
          <ShowErrors.Provider value={attempted}>
            <fieldset disabled={adding} className="space-y-3">
              {children}
            </fieldset>
          </ShowErrors.Provider>
        )}
        {checking && (
          <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
            <Spinner aria-hidden className="size-4" />
            Testing…
          </p>
        )}
        {error !== null && (
          <p role="alert" className="text-sm text-destructive">
            {errorText(error)}
          </p>
        )}
        {shown && !checking && <Summary summary={shown} />}
      </div>
      <DialogFooter className="mx-0 mb-0 shrink-0 flex-row justify-end bg-transparent p-0">
        <Button
          type="button"
          size="sm"
          variant="ghost"
          data-settings-dialog-action="Cancel"
          onClick={() => onOpenChange(false)}
        >
          Cancel
        </Button>
        {check && (
          <Button
            type="button"
            size="sm"
            variant={addLeads ? "outline" : "default"}
            {...parts.control("test", {
              ...SETTINGS_NO_TOOLTIP,
              name: checking ? { alternative: "busy" } : undefined,
              outside: {},
            })}
            disabled={checking || adding}
            onClick={() => void runCheck()}
          >
            {checking ? "Testing…" : "Test"}
          </Button>
        )}
        <Button
          type="button"
          size="sm"
          variant={addLeads ? "default" : "secondary"}
          {...parts.control("save", {
            ...SETTINGS_NO_TOOLTIP,
            name: adding ? { alternative: "busy" } : undefined,
            outside: {},
          })}
          disabled={!ready || checking || adding}
          onClick={() => void runAdd()}
        >
          {adding ? save.busy : save.label}
        </Button>
      </DialogFooter>
    </form>
  );
}

/**
 * The one dialog every add flow uses: fields, an optional Test that shows what was found, then
 * Add. It knows nothing about what is added, so each flow supplies fields, test and save.
 */
export function AddFlowDialog({ open, onOpenChange, ...rest }: AddFlowDialogProps) {
  const parts = useSettingsOverlayParts();
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        {...parts.overlay()}
        onOpenAutoFocus={(event) => {
          // Steps come before fields, so a flow that has them starts on the first one's link.
          const body = event.target as HTMLElement | null;
          const first =
            body?.querySelector<HTMLElement>("[data-add-flow-start]") ??
            body?.querySelector<HTMLElement>("[data-add-flow-body] input:not([disabled])");
          if (first) {
            event.preventDefault();
            first.focus();
          }
        }}
        className={cn(DIALOG_SHELL, "sm:max-w-lg")}
      >
        {open && <AddFlowBody onOpenChange={onOpenChange} {...rest} />}
      </DialogContent>
    </Dialog>
  );
}
