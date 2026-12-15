// The design kit a space frame gets: its stylesheet, and the values of its tokens read from the
// app's own theme. Values are read, not copied, so the frame keeps matching the host when the
// palette or the scheme changes.

import type { SpaceTheme } from "./spaceProtocol";

export type { SpaceTheme } from "./spaceProtocol";

/**
 * The kit's stylesheet, which the host injects into every frame. Nothing in it applies to a page
 * that does not ask: tokens are custom properties and components are classes, and `.zof-neutral-page` is
 * the one page-level rule. The `:root` block holds fallbacks used until the host sends live values.
 * Keep it free of backticks, `${`, and backslashes.
 */
export const SPACE_DESIGN_KIT_CSS = `
:root {
  --zof-neutral-scheme: light;
  --zof-neutral-bg: Canvas;
  --zof-neutral-surface: Canvas;
  --zof-neutral-surface-inset: color-mix(in srgb, CanvasText 6%, Canvas);
  --zof-neutral-hover: color-mix(in srgb, CanvasText 8%, Canvas);
  --zof-neutral-text: CanvasText;
  --zof-neutral-text-muted: GrayText;
  --zof-neutral-link: LinkText;
  --zof-neutral-border: color-mix(in srgb, CanvasText 16%, Canvas);
  --zof-neutral-input-border: GrayText;
  --zof-neutral-action: CanvasText;
  --zof-neutral-on-action: Canvas;
  --zof-neutral-accent: Highlight;
  --zof-neutral-ring: Highlight;
  --zof-neutral-danger: CanvasText;
  --zof-neutral-on-danger: Canvas;
  --zof-neutral-success: CanvasText;
  --zof-neutral-warning: CanvasText;
  --zof-neutral-info: CanvasText;
  --zof-neutral-radius: 0.5rem;
  --zof-neutral-font: system-ui, sans-serif;
  --zof-neutral-ui-font-size: 14px;
}

.zof-neutral-page {
  box-sizing: border-box;
  min-height: 100vh;
  margin: 0;
  padding: 1rem;
  background: var(--zof-neutral-bg);
  color: var(--zof-neutral-text);
  color-scheme: var(--zof-neutral-scheme);
  font-family: var(--zof-neutral-font);
  font-size: var(--zof-neutral-ui-font-size);
  line-height: 1.5;
}

.zof-neutral-page *,
.zof-neutral-page *::before,
.zof-neutral-page *::after {
  box-sizing: border-box;
}

.zof-neutral-page [hidden] {
  display: none !important;
}

.zof-neutral-stack {
  display: flex;
  flex-direction: column;
  gap: 0.75em;
}

.zof-neutral-cluster {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5em;
}

.zof-neutral-title {
  margin: 0;
  font-size: 1.25em;
  font-weight: 600;
  line-height: 1.3;
}

.zof-neutral-subtle {
  margin: 0;
  font-size: 0.875em;
  color: var(--zof-neutral-text-muted);
}

.zof-neutral-link {
  color: var(--zof-neutral-link);
  text-decoration: underline;
  text-underline-offset: 0.2em;
}

.zof-neutral-card {
  padding: 1em 1.125em;
  background: var(--zof-neutral-surface);
  color: var(--zof-neutral-text);
  border: 1px solid var(--zof-neutral-border);
  border-radius: var(--zof-neutral-radius);
}

.zof-neutral-list {
  margin: 0;
  padding: 0;
  list-style: none;
  overflow: hidden;
  background: var(--zof-neutral-surface);
  color: var(--zof-neutral-text);
  border: 1px solid var(--zof-neutral-border);
  border-radius: var(--zof-neutral-radius);
}

.zof-neutral-row {
  display: flex;
  align-items: center;
  gap: 0.75em;
  min-height: 2.5em;
  padding: 0.5em 0.75em;
  color: var(--zof-neutral-text);
}

.zof-neutral-row + .zof-neutral-row {
  border-top: 1px solid var(--zof-neutral-border);
}

.zof-neutral-row:not(.zof-neutral-working):hover {
  background: var(--zof-neutral-hover);
}

.zof-neutral-row__main {
  flex: 1 1 auto;
  min-width: 0;
  overflow-wrap: anywhere;
}

.zof-neutral-row__end {
  display: flex;
  flex: none;
  align-items: center;
  gap: 0.5em;
}

.zof-neutral-list:empty {
  display: none;
}

.zof-neutral-empty {
  padding: 2em 1em;
  text-align: center;
  color: var(--zof-neutral-text-muted);
  border: 1px dashed var(--zof-neutral-border);
  border-radius: var(--zof-neutral-radius);
}

.zof-neutral-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.4em;
  padding: 0.1em 0.55em;
  white-space: nowrap;
  font-size: 0.8125em;
  line-height: 1.6;
  color: var(--zof-neutral-text);
  background: var(--zof-neutral-surface-inset);
  border: 1px solid var(--zof-neutral-border);
  border-radius: 999px;
}

.zof-neutral-badge::before {
  content: "";
  flex: none;
  width: 0.5em;
  height: 0.5em;
  border-radius: 50%;
  background: var(--zof-neutral-text-muted);
}

.zof-neutral-badge--success::before {
  background: var(--zof-neutral-success);
}

.zof-neutral-badge--warning::before {
  background: var(--zof-neutral-warning);
}

.zof-neutral-badge--danger::before {
  background: var(--zof-neutral-danger);
}

.zof-neutral-badge--info::before {
  background: var(--zof-neutral-info);
}

.zof-neutral-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.4em;
  min-height: 2.25em;
  padding: 0.35em 0.85em;
  font: inherit;
  font-weight: 500;
  line-height: 1.2;
  white-space: nowrap;
  user-select: none;
  cursor: pointer;
  color: var(--zof-neutral-text);
  background: var(--zof-neutral-surface);
  border: 1px solid transparent;
  border-radius: var(--zof-neutral-radius);
}

.zof-neutral-button--primary {
  color: var(--zof-neutral-on-action);
  background: var(--zof-neutral-action);
  border-color: var(--zof-neutral-action);
}

.zof-neutral-button--primary:hover:enabled {
  background: color-mix(in srgb, var(--zof-neutral-action) 88%, var(--zof-neutral-text));
}

.zof-neutral-button--secondary {
  color: var(--zof-neutral-text);
  background: var(--zof-neutral-surface);
  border-color: var(--zof-neutral-input-border);
}

.zof-neutral-button--secondary:hover:enabled {
  background: var(--zof-neutral-hover);
}

.zof-neutral-button--danger {
  color: var(--zof-neutral-on-danger);
  background: var(--zof-neutral-danger);
  border-color: var(--zof-neutral-danger);
}

.zof-neutral-button--danger:hover:enabled {
  background: color-mix(in srgb, var(--zof-neutral-danger) 88%, var(--zof-neutral-text));
}

.zof-neutral-button:focus-visible,
.zof-neutral-input:focus-visible,
.zof-neutral-textarea:focus-visible {
  outline: 2px solid var(--zof-neutral-ring);
  outline-offset: 2px;
}

.zof-neutral-button:disabled,
.zof-neutral-button[aria-disabled="true"] {
  cursor: not-allowed;
  opacity: 0.5;
}

.zof-neutral-button[aria-busy="true"] {
  cursor: progress;
}

.zof-neutral-button[aria-busy="true"]::before,
.zof-neutral-spinner {
  content: "";
  flex: none;
  display: inline-block;
  width: 0.9em;
  height: 0.9em;
  border: 2px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
}

.zof-neutral-working {
  display: flex;
  align-items: center;
  gap: 0.5em;
  min-height: 2.25em;
  font-size: 0.875em;
  color: var(--zof-neutral-text-muted);
}

.zof-neutral-input,
.zof-neutral-textarea {
  display: block;
  width: 100%;
  min-height: 2.25em;
  padding: 0.4em 0.6em;
  font: inherit;
  color: var(--zof-neutral-text);
  background: var(--zof-neutral-bg);
  border: 1px solid var(--zof-neutral-input-border);
  border-radius: var(--zof-neutral-radius);
}

.zof-neutral-textarea {
  min-height: 5em;
  resize: vertical;
}

.zof-neutral-input::placeholder,
.zof-neutral-textarea::placeholder {
  color: var(--zof-neutral-text-muted);
  opacity: 1;
}

.zof-neutral-input[aria-invalid="true"],
.zof-neutral-textarea[aria-invalid="true"] {
  border-color: var(--zof-neutral-danger);
}

.zof-neutral-input:disabled,
.zof-neutral-textarea:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.zof-neutral-error:empty {
  display: none;
}

.zof-neutral-error {
  margin: 0;
  padding-left: 0.6em;
  border-left: 3px solid var(--zof-neutral-danger);
  color: var(--zof-neutral-danger);
  font-size: 0.875em;
  overflow-wrap: anywhere;
}

@media (prefers-reduced-motion: no-preference) {
  .zof-neutral-spinner,
  .zof-neutral-button[aria-busy="true"]::before {
    animation: zof-neutral-spin 0.8s linear infinite;
  }

  .zof-neutral-button,
  .zof-neutral-row,
  .zof-neutral-input,
  .zof-neutral-textarea {
    transition: background-color 0.15s ease, border-color 0.15s ease;
  }
}

@keyframes zof-neutral-spin {
  to {
    transform: rotate(360deg);
  }
}
`;

/** A token of the kit, named as a page reads it (`var(--zof-neutral-text)`). */
export type SpaceThemeTokenSourceName = keyof typeof SPACE_THEME_TOKEN_SOURCES;

/** Each token's value comes from the app's CSS variable of this name. */
export const SPACE_THEME_TOKEN_SOURCES = {
  "--zof-neutral-bg": "--background",
  "--zof-neutral-surface": "--card-solid",
  "--zof-neutral-surface-inset": "--secondary",
  "--zof-neutral-hover": "--accent",
  "--zof-neutral-text": "--foreground",
  "--zof-neutral-text-muted": "--muted-foreground",
  "--zof-neutral-link": "--link",
  "--zof-neutral-border": "--border",
  // A control's edge needs 3:1 against the page, which the app's border tokens do not reach.
  "--zof-neutral-input-border": "--muted-foreground",
  "--zof-neutral-action": "--primary-cta",
  "--zof-neutral-on-action": "--primary-cta-foreground",
  "--zof-neutral-accent": "--primary",
  "--zof-neutral-ring": "--ring",
  "--zof-neutral-danger": "--destructive",
  // Text on a filled danger control: the page background contrasts with it in both schemes.
  "--zof-neutral-on-danger": "--background",
  "--zof-neutral-success": "--success",
  "--zof-neutral-warning": "--warning",
  "--zof-neutral-info": "--info",
  "--zof-neutral-radius": "--radius",
} as const;

/** Tokens the host derives from the document rather than one app variable. */
export const SPACE_THEME_DERIVED_TOKEN_NAMES = [
  "--zof-neutral-font",
  "--zof-neutral-ui-font-size",
  "--zof-neutral-scheme",
] as const;

/** Every token the host sends. The frame applies only these names. */
export const SPACE_THEME_TOKEN_NAMES: readonly string[] = [
  ...Object.keys(SPACE_THEME_TOKEN_SOURCES),
  ...SPACE_THEME_DERIVED_TOKEN_NAMES,
];

/**
 * Text and surface pairs the kit's components draw, with the least WCAG contrast each must reach
 * in both schemes. Status colours are not text colours here: a badge's label is the text, and its
 * dot only repeats it.
 */
export const SPACE_KIT_CONTRAST_PAIRS: readonly {
  text: SpaceThemeTokenSourceName;
  background: SpaceThemeTokenSourceName;
  minimum: 3 | 4.5;
}[] = [
  { text: "--zof-neutral-text", background: "--zof-neutral-bg", minimum: 4.5 },
  { text: "--zof-neutral-text", background: "--zof-neutral-surface", minimum: 4.5 },
  { text: "--zof-neutral-text", background: "--zof-neutral-surface-inset", minimum: 4.5 },
  { text: "--zof-neutral-text", background: "--zof-neutral-hover", minimum: 4.5 },
  { text: "--zof-neutral-text-muted", background: "--zof-neutral-bg", minimum: 4.5 },
  { text: "--zof-neutral-text-muted", background: "--zof-neutral-surface", minimum: 4.5 },
  { text: "--zof-neutral-link", background: "--zof-neutral-bg", minimum: 4.5 },
  { text: "--zof-neutral-link", background: "--zof-neutral-surface", minimum: 4.5 },
  { text: "--zof-neutral-danger", background: "--zof-neutral-bg", minimum: 4.5 },
  { text: "--zof-neutral-danger", background: "--zof-neutral-surface", minimum: 4.5 },
  { text: "--zof-neutral-on-action", background: "--zof-neutral-action", minimum: 4.5 },
  { text: "--zof-neutral-on-danger", background: "--zof-neutral-danger", minimum: 4.5 },
  { text: "--zof-neutral-input-border", background: "--zof-neutral-bg", minimum: 3 },
  { text: "--zof-neutral-action", background: "--zof-neutral-bg", minimum: 3 },
  { text: "--zof-neutral-ring", background: "--zof-neutral-bg", minimum: 3 },
  { text: "--zof-neutral-ring", background: "--zof-neutral-surface", minimum: 3 },
];

/**
 * The app's theme as the host reads it. `root` holds the tokens' values (the innermost theme root),
 * `dark` is the app's scheme, and `text` is the element the app's text inherits its size and font from.
 * `computed` is `getComputedStyle`.
 */
export interface SpaceThemeSource {
  root: unknown;
  dark: boolean;
  text: unknown;
  computed: (element: unknown) => {
    getPropertyValue: (name: string) => string;
    fontSize: string;
    fontFamily: string;
  };
}

/**
 * Reads the app's current theme. A token whose app variable is empty is left out, so the frame
 * keeps its fallback for it.
 */
export function readSpaceTheme(source: SpaceThemeSource): SpaceTheme {
  const rootStyle = source.computed(source.root);
  const textStyle = source.computed(source.text);
  const tokens: Record<string, string> = {};
  for (const [token, appVariable] of Object.entries(SPACE_THEME_TOKEN_SOURCES)) {
    const value = rootStyle.getPropertyValue(appVariable).trim();
    if (value !== "") tokens[token] = value;
  }
  tokens["--zof-neutral-font"] = textStyle.fontFamily.trim();
  tokens["--zof-neutral-ui-font-size"] = textStyle.fontSize.trim();
  return { colorScheme: source.dark ? "dark" : "light", tokens };
}
