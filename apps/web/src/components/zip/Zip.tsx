import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";
import { watchAttention } from "@/components/useEyeTracking";
import { cn } from "@/lib/utils";
import bodyArt from "./art/body.webp";
import handLeftArt from "./art/hand-left.webp";
import handRightArt from "./art/hand-right.webp";
import headArt from "./art/head.webp";
import type { ZipAction } from "./zipActions";
import { playZipCue } from "./zipSound";
import { type ZipPlayOptions, ZipPuppet } from "./zipPuppet";
import { ZIP_SCENE_SPECS, ZipDirector, type ZipCue, type ZipScene } from "./zipScenes";
import "./zip.css";

const WAVED_ON_KEY = "zof-neutral:zip-waved-on";

export interface ZipHandle {
  play: (actions: readonly ZipAction[], options?: ZipPlayOptions) => void;
  rest: () => void;
}

interface ZipProps {
  scene: ZipScene;
  /** Width and height in pixels. */
  size: number;
  /** Where a scene that points should point: 0 is right, 90 is down. */
  pointAngle?: number;
  /** What Zip says when it is the only status; otherwise it is decoration. */
  label?: string;
  /** Makes Zip a button that answers a click. */
  onTap?: () => void;
  /** Answers a moment that deserves a sound; plays it unless told otherwise. */
  onCue?: (cue: ZipCue) => void;
  /** Moves even beside another moving Zip; only for showing several at once. */
  alwaysMoves?: boolean;
  className?: string;
}

// Only the Zip that arrived last moves; the others on the page keep still.
const onStage: (() => void)[] = [];
const isOnStage = (update: () => void) => onStage.at(-1) === update;

function firstTimeToday(): boolean {
  const today = new Date().toDateString();
  try {
    if (localStorage.getItem(WAVED_ON_KEY) === today) return false;
    localStorage.setItem(WAVED_ON_KEY, today);
    return true;
  } catch {
    return false;
  }
}

/** Zip, Neutral's character. Say what is going on with `scene`; Zip decides what to do about it. */
export const Zip = forwardRef<ZipHandle, ZipProps>(function Zip(
  { scene, size, pointAngle = 0, label, onTap, onCue = playZipCue, alwaysMoves = false, className },
  ref,
) {
  const rootRef = useRef<HTMLSpanElement>(null);
  const puppetRef = useRef<ZipPuppet | null>(null);
  const directorRef = useRef<ZipDirector | null>(null);
  directorRef.current ??= new ZipDirector();
  const arrivedInRef = useRef<ZipScene | null>(null);
  const [moving, setMoving] = useState(true);
  const onCueRef = useRef(onCue);
  onCueRef.current = onCue;

  useImperativeHandle(ref, () => ({
    play: (actions, options) => puppetRef.current?.play(actions, options),
    rest: () => puppetRef.current?.rest(),
  }));

  useEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    const mayMove = () => alwaysMoves || isOnStage(update);
    const puppet = new ZipPuppet(root, () => !reducedMotion?.matches && mayMove());
    puppetRef.current = puppet;

    let onScreen = true;
    function update() {
      const paused = !onScreen || document.hidden;
      root!.toggleAttribute("data-paused", paused);
      puppet.setPaused(paused);
      setMoving(mayMove());
    }
    onStage.push(update);
    for (const refresh of onStage) refresh();

    const observer =
      typeof IntersectionObserver === "undefined"
        ? null
        : new IntersectionObserver(([entry]) => {
            onScreen = entry?.isIntersecting ?? true;
            update();
          });
    observer?.observe(root);
    document.addEventListener("visibilitychange", update);

    const stopWatching = watchAttention((target) => {
      if (!mayMove() || !onScreen || reducedMotion?.matches) return;
      const box = root.getBoundingClientRect();
      const x = target ? Math.tanh(((target.x - box.left) / box.width - 0.5) * 1.6) : 0;
      const y = target ? Math.tanh(((target.y - box.top) / box.height - 0.4) * 1.6) : 0;
      root.style.setProperty("--zip-gaze-x", `${(x * 8).toFixed(2)}%`);
      // The eyes' opening leans, so looking sideways also moves them along the lean.
      root.style.setProperty("--zip-gaze-y", `${(y * 1.2 - x * 0.93).toFixed(2)}%`);
      root.style.setProperty("--zip-turn", `${(x * 3).toFixed(2)}deg`);
    });

    return () => {
      stopWatching();
      observer?.disconnect();
      document.removeEventListener("visibilitychange", update);
      onStage.splice(onStage.indexOf(update), 1);
      for (const refresh of onStage) refresh();
      puppet.stop();
      puppetRef.current = null;
      arrivedInRef.current = null;
    };
  }, [alwaysMoves]);

  useEffect(() => {
    const puppet = puppetRef.current;
    const director = directorRef.current;
    const root = rootRef.current;
    if (!puppet || !director || !root) return;
    const spec = ZIP_SCENE_SPECS[scene];
    let timer = 0;
    const later = (ms: number, then: () => void) => {
      timer = window.setTimeout(then, ms);
    };
    const idle = () => {
      const { idle: choices, idleEverySeconds } = spec;
      if (!choices || !idleEverySeconds) return;
      later(director.wait(idleEverySeconds), () => {
        const actions = root.hasAttribute("data-paused") ? null : director.pick(choices);
        const ms = actions ? puppet.play(actions) : 0;
        later(ms, idle);
      });
    };
    const settle = () => {
      if (spec.hold) puppet.play(spec.hold, { hold: true, angle: pointAngle });
      idle();
    };

    const isNew = arrivedInRef.current !== scene;
    arrivedInRef.current = scene;
    if (!moving) {
      // Another Zip moves now: keep the scene's pose, without its motion.
      puppet.stop();
      if (spec.hold) puppet.play(spec.hold, { hold: true, angle: pointAngle });
      if (spec.cue && isNew && !spec.enterOncePerDay) onCueRef.current(spec.cue);
      return;
    }
    puppet.rest();
    const arrives = isNew && spec.enter && (!spec.enterOncePerDay || firstTimeToday());
    const actions = arrives && spec.enter ? director.pick(spec.enter) : null;
    if (spec.cue && isNew && (!spec.enter || arrives)) onCueRef.current(spec.cue);
    if (actions) later(puppet.play(actions), settle);
    else settle();
    return () => window.clearTimeout(timer);
  }, [scene, pointAngle, moving]);

  return (
    <span
      ref={rootRef}
      className={cn("zip", className)}
      style={{ width: size, fontSize: size / 12 }}
      data-zip-scene={scene}
      data-still={moving ? undefined : ""}
      role={label && !onTap ? "img" : undefined}
      aria-label={label && !onTap ? label : undefined}
      aria-hidden={label || onTap ? undefined : true}
    >
      <span className="zip-glow" />
      <span className="zip-layer zip-float">
        <span className="zip-layer zip-turn">
          <span className="zip-layer" data-zip-part="bot">
            <span className="zip-layer" data-zip-part="body">
              <img className="zip-body" src={bodyArt} alt="" draggable={false} />
            </span>
            <span className="zip-layer" data-zip-part="head">
              <img className="zip-head" src={headArt} alt="" draggable={false} />
              <span className="zip-slot">
                <span className="zip-gaze">
                  <span className="zip-layer" data-zip-part="gaze">
                    <span className="zip-blink">
                      <span className="zip-layer" data-zip-part="eyes">
                        <span className="zip-eye zip-eye-left" />
                        <span className="zip-eye zip-eye-right" data-zip-part="eyeRight" />
                      </span>
                    </span>
                  </span>
                </span>
                <span className="zip-beam-layer" data-zip-part="beam">
                  <span className="zip-beam" />
                </span>
              </span>
            </span>
            <span className="zip-layer" data-zip-part="handLeft">
              <img className="zip-hand-left" src={handLeftArt} alt="" draggable={false} />
            </span>
            <span className="zip-layer" data-zip-part="handRight">
              <img className="zip-hand-right" src={handRightArt} alt="" draggable={false} />
            </span>
          </span>
        </span>
      </span>
      {onTap && (
        <button
          type="button"
          className="zip-tap"
          aria-label={label ?? "Say hello"}
          onClick={onTap}
        />
      )}
    </span>
  );
});
