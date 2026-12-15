import { type RefObject, useEffect } from "react";
import { createTextFieldMirror } from "@/lib/textFieldMirror";

/** Where a mascot's eyes sit in its own viewBox, and how far its pupils may travel. */
export interface EyeGeometry {
  viewBox: { width: number; height: number };
  // In pupil-group document order, so pupils[i] pairs with eyeCenters[i].
  eyeCenters: readonly { cx: number; cy: number }[];
  maxOffset: number;
  pupilSelector: string;
}

interface ScreenPoint {
  x: number;
  y: number;
}
type TextField = HTMLTextAreaElement | HTMLInputElement;

// <input> types that hold text a caret moves through. Buttons, checkboxes,
// ranges, etc. carry no caret, so focusing them keeps the gaze on the pointer.
const CARET_INPUT_TYPES = new Set([
  "text",
  "search",
  "url",
  "tel",
  "email",
  "password",
  "number",
  "",
]);

// Text fields whose caret the mascot should follow while focused: <textarea>, a
// text-bearing <input>, or a contenteditable host.
function isTrackedTextField(node: EventTarget | null): node is HTMLElement {
  if (!(node instanceof HTMLElement)) return false;
  if (node instanceof HTMLTextAreaElement) return true;
  if (node instanceof HTMLInputElement) return CARET_INPUT_TYPES.has(node.type);
  return node.isContentEditable;
}

// Screen-space point of the caret inside a <textarea>/<input>. There is no
// native caret-rect API, so a hidden <div> mirrors the field's text layout and
// a DOM Range measures the real character before the caret. Only the direction
// to the caret matters (the pupil is normalized onto the eye rim), so sub-pixel
// differences are invisible.
function textFieldCaretPoint(el: TextField): ScreenPoint | null {
  const doc = el.ownerDocument;
  const win = doc.defaultView;
  if (!win) return null;

  const cs = win.getComputedStyle(el);
  const padLeft = parseFloat(cs.paddingLeft) || 0;
  const padTop = parseFloat(cs.paddingTop) || 0;
  const borderLeft = parseFloat(cs.borderLeftWidth) || 0;
  const borderTop = parseFloat(cs.borderTopWidth) || 0;

  const mirror = createTextFieldMirror(el, cs);
  mirror.textContent = el.value;

  // Default to the content box's top-left (caret at the very start, empty
  // field, or a layout-less environment like jsdom where Range rects are
  // unavailable). A real character rect overrides it below.
  let localLeft = 0;
  let localTop = 0;
  let caretHeight = parseFloat(cs.lineHeight) || 0;

  // Always remove the mirror, even if a measurement throws (a browser Range
  // quirk, or the field detaching mid-frame): this runs on every tracked
  // event via rAF, so a leaked node would accumulate one hidden <div> per
  // frame and the uncaught throw would kill all subsequent tracking.
  doc.body.appendChild(mirror);
  try {
    const node = mirror.firstChild;
    // Clamp against the mirrored text length: selectionStart can momentarily
    // lead el.value (controlled inputs, IME composition), and an out-of-range
    // index would make Range.setStart throw.
    const textLength = node?.textContent?.length ?? 0;
    const caretIndex = Math.min(el.selectionStart ?? el.value.length, textLength);
    const mirrorRect = mirror.getBoundingClientRect();

    if (node && caretIndex > 0) {
      // The character before the caret; its trailing edge is where the caret
      // rides, so the caret only drops to the next line once that glyph wraps.
      // getClientRects() splits at a line wrap \u2014 the last rect is on the caret's
      // line.
      const range = doc.createRange();
      range.setStart(node, caretIndex - 1);
      range.setEnd(node, caretIndex);
      const rects = typeof range.getClientRects === "function" ? range.getClientRects() : null;
      const r =
        rects && rects.length > 0
          ? rects[rects.length - 1]
          : typeof range.getBoundingClientRect === "function"
            ? range.getBoundingClientRect()
            : null;
      if (r && (r.width > 0 || r.height > 0 || r.right > 0 || r.top > 0)) {
        localLeft = r.right - mirrorRect.left;
        localTop = r.top - mirrorRect.top;
        caretHeight = r.height;
      }
    }
  } finally {
    doc.body.removeChild(mirror);
  }

  const rect = el.getBoundingClientRect();
  // The mirror's zero-padding/zero-border content box starts at its own
  // top-left, so a local offset maps to the field's content origin (border +
  // padding inside the field's border box), adjusted for the field's scroll.
  return {
    x: rect.left + borderLeft + padLeft + localLeft - el.scrollLeft,
    y: rect.top + borderTop + padTop + localTop - el.scrollTop + caretHeight / 2,
  };
}

// Screen-space point of the caret in a contenteditable host, taken from the
// collapsed selection's client rect. Returns null when there's no live
// caret rect to read.
function contentEditableCaretPoint(win: Window): ScreenPoint | null {
  const sel = win.getSelection();
  if (!sel || sel.rangeCount === 0) return null;
  const range = sel.getRangeAt(0).cloneRange();
  range.collapse(false);
  const rect = range.getClientRects()[0] ?? range.getBoundingClientRect();
  if (!rect || (rect.width === 0 && rect.height === 0 && rect.left === 0 && rect.top === 0)) {
    return null;
  }
  return { x: rect.left, y: rect.top + rect.height / 2 };
}

// Where the focused text field's caret sits on screen, or null if it can't be
// resolved (whereupon the gaze falls back to the pointer).
function caretPointFor(field: HTMLElement): ScreenPoint | null {
  if (field instanceof HTMLTextAreaElement || field instanceof HTMLInputElement) {
    return textFieldCaretPoint(field);
  }
  const win = field.ownerDocument.defaultView;
  return win ? contentEditableCaretPoint(win) : null;
}

/**
 * Slides a mascot's pupils toward whatever the user last moved: the pointer,
 * or the caret of the focused text field. Pupils rest centered until the first
 * real activity, and stay centered under `prefers-reduced-motion`. Updates are
 * written straight to the DOM in one rAF, so tracking never re-renders React.
 */
export function useEyeTracking(svgRef: RefObject<SVGSVGElement | null>, geometry: EyeGeometry) {
  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return;
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;

    // Class-selector contract with the icon (pinned by its test);
    // querySelectorAll fails silently, so a rename would freeze the eyes.
    const { viewBox, eyeCenters, maxOffset, pupilSelector } = geometry;
    const pupils = Array.from(svg.querySelectorAll<SVGGElement>(pupilSelector));
    for (const pupil of pupils) {
      // Smooths each pupil's slide toward its target rather than snapping.
      pupil.style.transition = "transform 90ms ease-out";
      pupil.style.willChange = "transform";
    }

    let frame = 0;
    let pointer: ScreenPoint | null = null;
    // The focused text field whose caret the mascot can watch, or null when no
    // tracked field is focused.
    let activeField: HTMLElement | null = null;
    // What the user last moved decides where the mascot looks. null (nothing yet)
    // keeps the pupils centered; tracking only starts on the first
    // genuine activity, never on mount or on the composer's autofocus alone.
    let source: "pointer" | "caret" | null = null;

    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(apply);
    };

    const apply = () => {
      frame = 0;
      // React can unmount the focused field (route change, conditional render)
      // without always delivering a matching focusout, leaving activeField
      // pointing at a detached node whose rect measures as (0,0), so the gaze would
      // aim at the top-left corner. Drop a disconnected field back to the
      // pointer so the pupils rest centered instead.
      if (activeField && !activeField.isConnected) {
        activeField = null;
        if (source === "caret") source = "pointer";
      }
      // Follow the last-moved source; if the caret can't be resolved, fall
      // back to the pointer. Neither source yet → leave the pupils centered.
      const target =
        source === "caret" && activeField
          ? (caretPointFor(activeField) ?? pointer)
          : source === "pointer"
            ? pointer
            : null;
      if (!target) {
        // Tracking started but there's nothing to aim at yet (e.g. blurred
        // before the mouse ever moved): rest the pupils centered rather than
        // leaving them stuck at the last offset. On mount (source === null)
        // nothing is written, so the pupils stay untouched.
        if (source !== null) {
          for (const pupil of pupils) pupil.style.transform = "translate(0px, 0px)";
        }
        return;
      }
      const rect = svg.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) return;
      eyeCenters.forEach((eye, i) => {
        const pupil = pupils[i];
        if (!pupil) return;
        // Eye center in screen space. The viewBox maps uniformly into the
        // rendered box (matching aspect ratio, default preserveAspectRatio),
        // so a single scale per axis is exact.
        const eyeX = rect.left + (eye.cx / viewBox.width) * rect.width;
        const eyeY = rect.top + (eye.cy / viewBox.height) * rect.height;
        const dx = target.x - eyeX;
        const dy = target.y - eyeY;
        const dist = Math.hypot(dx, dy);
        if (dist < 0.0001) {
          pupil.style.transform = "translate(0px, 0px)";
          return;
        }
        // Always ride the rim toward the target. translate() px units on an
        // SVG element resolve to user-space units, so maxOffset is correct.
        const tx = (dx / dist) * maxOffset;
        const ty = (dy / dist) * maxOffset;
        pupil.style.transform = `translate(${tx.toFixed(3)}px, ${ty.toFixed(3)}px)`;
      });
    };

    const onMove = (e: PointerEvent) => {
      pointer = { x: e.clientX, y: e.clientY };
      // The mouse just moved, so the mascot watches the pointer — even if a text
      // field is focused.
      source = "pointer";
      schedule();
    };

    // Focusing a field only makes it eligible for caret-tracking; it must NOT
    // move the gaze itself, or the composer's autofocus on mount would steal
    // it before the user does anything.
    const onFocusIn = (e: FocusEvent) => {
      if (isTrackedTextField(e.target)) {
        activeField = e.target as HTMLElement;
      }
    };

    const onFocusOut = (e: FocusEvent) => {
      if (e.target === activeField) {
        activeField = null;
        if (source === "caret") {
          source = "pointer";
          schedule();
        }
      }
    };

    // A genuine user-initiated caret move within the focused field (typing,
    // paste/delete, arrow/Home/End navigation, click-to-reposition): pull
    // the gaze to it. Scoped to the active field so input/click elsewhere
    // (a button, another field) while it's focused doesn't hijack the gaze.
    const onCaretMoved = (e: Event) => {
      const t = e.target;
      if (activeField && t instanceof Node && (t === activeField || activeField.contains(t))) {
        source = "caret";
        schedule();
      }
    };

    const CARET_NAV_KEYS = new Set([
      "ArrowLeft",
      "ArrowRight",
      "ArrowUp",
      "ArrowDown",
      "Home",
      "End",
      "PageUp",
      "PageDown",
    ]);
    // Read after the key so selectionStart reflects the new caret position.
    const onKeyUp = (e: KeyboardEvent) => {
      if (CARET_NAV_KEYS.has(e.key)) onCaretMoved(e);
    };

    // Keep the caret in view as its field scrolls or the layout shifts, but
    // only while the mascot is actually watching the caret.
    const onCaretMaybeShifted = () => {
      if (source === "caret" && activeField) schedule();
    };

    // The composer autofocuses before this effect attaches its focusin
    // listener, so that first focusin is missed. Adopt an already-focused
    // field here so the first keystroke tracks the caret. Deliberately does
    // NOT set `source` or schedule — the pupils stay centered until the user
    // actually moves the mouse or the caret.
    if (isTrackedTextField(document.activeElement)) {
      activeField = document.activeElement;
    }

    window.addEventListener("pointermove", onMove, { passive: true });
    window.addEventListener("focusin", onFocusIn);
    window.addEventListener("focusout", onFocusOut);
    document.addEventListener("input", onCaretMoved, true);
    document.addEventListener("keyup", onKeyUp, true);
    document.addEventListener("click", onCaretMoved, true);
    window.addEventListener("scroll", onCaretMaybeShifted, true);
    window.addEventListener("resize", onCaretMaybeShifted);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("focusin", onFocusIn);
      window.removeEventListener("focusout", onFocusOut);
      document.removeEventListener("input", onCaretMoved, true);
      document.removeEventListener("keyup", onKeyUp, true);
      document.removeEventListener("click", onCaretMoved, true);
      window.removeEventListener("scroll", onCaretMaybeShifted, true);
      window.removeEventListener("resize", onCaretMaybeShifted);
      if (frame) cancelAnimationFrame(frame);
    };
  }, [svgRef, geometry]);
}
