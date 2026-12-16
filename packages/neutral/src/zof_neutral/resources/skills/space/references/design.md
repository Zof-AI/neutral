# Design kit

Every space frame has the Zof Neutral design kit: tokens (custom properties) and components (classes).
Nothing in the kit changes a page until the page uses it. Put `class="zof-neutral-page"` on `<body>` for the
app's type, background and text colour, then use the classes below. Tokens work anywhere in the
page's styles: `color: var(--zof-neutral-text)`.

The values follow the viewer's light or dark scheme and the app's palette, and they update live
when the viewer changes them. Read colours from tokens; do not copy them into the page.

A page can override any token in its own `:root` rule. Keep the contrast rules below when you do.

## Tokens

| Token | Meaning | Text it may carry |
| --- | --- | --- |
| `--zof-neutral-bg` | Page background | `--zof-neutral-text`, `--zof-neutral-text-muted`, `--zof-neutral-link`, `--zof-neutral-danger` |
| `--zof-neutral-surface` | Card and list background | `--zof-neutral-text`, `--zof-neutral-text-muted`, `--zof-neutral-link`, `--zof-neutral-danger` |
| `--zof-neutral-surface-inset` | Chips and badges | `--zof-neutral-text` only |
| `--zof-neutral-hover` | Hovered row or button | `--zof-neutral-text` only |
| `--zof-neutral-text` | Body text | (the default) |
| `--zof-neutral-text-muted` | Secondary text | `--zof-neutral-bg` and `--zof-neutral-surface` only |
| `--zof-neutral-link` | Links | `--zof-neutral-bg` and `--zof-neutral-surface` |
| `--zof-neutral-danger` | Errors and destructive actions | `--zof-neutral-bg` and `--zof-neutral-surface`; or the fill of a danger button |
| `--zof-neutral-on-danger` | Text on the danger fill | `--zof-neutral-danger` only |
| `--zof-neutral-action` | Fill of the primary button | `--zof-neutral-on-action` only |
| `--zof-neutral-on-action` | Text on the primary fill | `--zof-neutral-action` only |
| `--zof-neutral-accent` | Brand accent for marks and fills | not text |
| `--zof-neutral-ring` | Focus outline | not text |
| `--zof-neutral-border` | Dividers and card edges | not text (decorative) |
| `--zof-neutral-input-border` | Control edges, 3:1 against the page | not text |
| `--zof-neutral-success`, `--zof-neutral-warning`, `--zof-neutral-info` | Status dots | not text; a label says the status |
| `--zof-neutral-radius` | Corner radius | not text |
| `--zof-neutral-font`, `--zof-neutral-ui-font-size` | Font family and base size (used by `.zof-neutral-page`) | not text |
| `--zof-neutral-scheme` | `light` or `dark`; sets `color-scheme` for `.zof-neutral-page` | not text |

In the default palette, every text and surface pair in the table meets WCAG AA (4.5:1 for text, 3:1 for
edges) in both schemes. Other built-in palettes use their own colours, and some pairs fall below AA in
them, such as danger text or secondary text on a surface. Check the pair if a page relies on it.

## Components

Each class works with `class` on any element. Put the `aria-` and `role` attributes shown on the
element itself.

- `.zof-neutral-page` on `<body>`: padding, base type, background and text colour.
- `.zof-neutral-stack` (a column with gaps) and `.zof-neutral-cluster` (a wrapping row with gaps): layout.
- `.zof-neutral-title` and `.zof-neutral-subtle`: a heading and a secondary line.
- `.zof-neutral-link`: a text link (the page cannot navigate; use `client.navigation`).
- `.zof-neutral-card`: a bordered surface.
- `.zof-neutral-list` with `.zof-neutral-row` children, each with `.zof-neutral-row__main` for its text and `.zof-neutral-row__end`
  for its controls. A row shows a hover state.
- `.zof-neutral-empty`: the empty state of a list.
- `.zof-neutral-badge`, with `.zof-neutral-badge--success`, `.zof-neutral-badge--warning`, `.zof-neutral-badge--danger` or
  `.zof-neutral-badge--info`: a label with a dot.
- `.zof-neutral-button`, with `.zof-neutral-button--primary`, `.zof-neutral-button--secondary` or `.zof-neutral-button--danger`.
  It has a focus ring.
  Disabled controls use the `disabled` attribute (the SDK sets it on controls it blocks, along with
  `aria-disabled="true"`).
- `.zof-neutral-input` and `.zof-neutral-textarea`: fields. Add `aria-invalid="true"` to a field with an error.
- `.zof-neutral-error`: an inline error line. Use `role="alert"` so the viewer hears it.
- `.zof-neutral-working`: a pending row, for example beside an item being added or an action running. Use
  `role="status"`, and put a `.zof-neutral-spinner` (decorative, `aria-hidden="true"`) in it.

## States

- Pending: a button with `aria-busy="true"` and `disabled` gets a spinner. A row or item being saved
  shows `.zof-neutral-working` until the call returns, then its record.
- Failed: show `.zof-neutral-error` next to the item, with a retry button.
- Disabled: `disabled` on the control. Do not hide it.
- Motion: spinners and transitions run only when the viewer has not asked for reduced motion.

## Example

```html
<body class="zof-neutral-page">
  <div class="zof-neutral-stack">
    <h1 class="zof-neutral-title">Ideas</h1>
    <ul class="zof-neutral-list">
      <li class="zof-neutral-row">
        <span class="zof-neutral-row__main">Faster feedback</span>
        <span class="zof-neutral-row__end"><span class="zof-neutral-badge zof-neutral-badge--success">Open</span></span>
      </li>
    </ul>
    <p class="zof-neutral-working" role="status" hidden><span class="zof-neutral-spinner" aria-hidden="true"></span>Adding…</p>
    <p class="zof-neutral-error" role="alert" hidden></p>
    <button type="button" class="zof-neutral-button zof-neutral-button--primary">Summarize</button>
  </div>
</body>
```
