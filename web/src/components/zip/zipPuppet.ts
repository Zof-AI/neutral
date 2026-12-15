import { type ZipAction, type ZipPart, zipActionPlan } from "./zipActions";

const POSE_MS = 420;
const SPARK_COLORS = ["#ff6627", "#f3ae15", "#269f7b"];
const SPARK_COUNT = 14;

export interface ZipPlayOptions {
  /** Keeps the action going until `rest` or the next held action. */
  hold?: boolean;
  /** Where `point` points: 0 is right, 90 is down. */
  angle?: number;
}

interface Running {
  poses: Animation[];
  others: Animation[];
  timer?: number;
}

/**
 * Moves Zip's parts with browser animations only, so nothing runs between actions. Moves add
 * up, which is what lets two actions play at once.
 */
export class ZipPuppet {
  private readonly parts = new Map<ZipPart, HTMLElement>();
  private readonly held = new Set<Running>();
  private readonly running = new Set<Running>();
  private readonly root: HTMLElement;
  private readonly motionAllowed: () => boolean;
  private paused = false;

  constructor(root: HTMLElement, motionAllowed: () => boolean) {
    this.root = root;
    this.motionAllowed = motionAllowed;
    for (const element of root.querySelectorAll<HTMLElement>("[data-zip-part]")) {
      this.parts.set(element.dataset.zipPart as ZipPart, element);
    }
  }

  /** Plays the actions together; returns how long the longest takes. */
  play(actions: readonly ZipAction[], { hold = false, angle }: ZipPlayOptions = {}): number {
    if (hold) this.rest();
    // What was playing makes way; only actions asked for together add up.
    for (const run of this.running) {
      if (this.held.has(run)) continue;
      window.clearTimeout(run.timer);
      this.letGo(run);
    }
    const moving = this.motionAllowed();
    let longest = 0;
    for (const action of actions) {
      const plan = zipActionPlan(action, angle);
      // Under reduced motion only a held pose shows, and it's simply there.
      if (!moving && !hold) continue;
      const run: Running = { poses: [], others: [] };
      for (const move of plan.moves) {
        const element = this.parts.get(move.part);
        if (!element?.animate) continue;
        if (move.kind === "pose") {
          run.poses.push(
            element.animate(move.frames, {
              duration: moving ? POSE_MS : 0,
              easing: "cubic-bezier(0.3, 0, 0.2, 1)",
              fill: "both",
              composite: "add",
            }),
          );
        } else if (moving) {
          run.others.push(
            element.animate(move.frames, {
              duration: move.ms ?? plan.ms,
              easing: "ease-in-out",
              iterations: move.kind === "loop" ? Infinity : 1,
              composite: "add",
            }),
          );
        }
      }
      this.running.add(run);
      if (hold) this.held.add(run);
      else run.timer = window.setTimeout(() => this.letGo(run), plan.ms);
      if (plan.sparks && moving) this.sparks();
      longest = Math.max(longest, plan.ms);
    }
    if (this.paused) this.setPaused(true);
    return longest;
  }

  /** Lets go of whatever is held. */
  rest(): void {
    for (const run of this.held) this.letGo(run);
    this.held.clear();
  }

  setPaused(paused: boolean): void {
    this.paused = paused;
    for (const run of this.running) {
      for (const animation of [...run.poses, ...run.others]) {
        if (paused) animation.pause();
        else if (animation.playState === "paused") animation.play();
      }
    }
  }

  stop(): void {
    for (const run of this.running) {
      window.clearTimeout(run.timer);
      for (const animation of [...run.poses, ...run.others]) animation.cancel();
    }
    this.running.clear();
    this.held.clear();
    for (const spark of this.root.querySelectorAll(".zip-spark")) spark.remove();
  }

  private letGo(run: Running): void {
    this.running.delete(run);
    for (const animation of run.others) animation.cancel();
    for (const pose of run.poses) {
      if (!this.motionAllowed()) {
        pose.cancel();
        continue;
      }
      pose.onfinish = () => pose.cancel();
      pose.reverse();
    }
  }

  private sparks(): void {
    const size = this.root.clientWidth;
    if (size < 64 || !this.root.animate) return;
    for (let index = 0; index < SPARK_COUNT; index += 1) {
      const spark = document.createElement("span");
      spark.className = "zip-spark";
      spark.style.background = SPARK_COLORS[index % SPARK_COLORS.length]!;
      this.root.append(spark);
      const angle = index * 2.4;
      const distance = size * (0.42 + Math.random() * 0.2);
      const x = Math.cos(angle) * distance;
      const y = Math.sin(angle) * distance;
      const burst = spark.animate(
        [
          { opacity: 0, transform: "scale(0.4)" },
          { opacity: 1, offset: 0.25 },
          { opacity: 0, transform: `translate(${x}px, ${y}px) rotate(100deg)` },
        ],
        { duration: 900 + Math.random() * 500, easing: "ease-out" },
      );
      burst.onfinish = () => spark.remove();
    }
  }
}
