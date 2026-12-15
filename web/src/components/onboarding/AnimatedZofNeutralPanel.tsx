// The onboarding card + animated blob panel + centered mascot.
//
// Ported from the design handoff, with `motion` replaced by CSS transitions
// (see AnimatedZofNeutralPanel.css) so we add no animation-library dependency —
// the card/panel resize between onboarding steps via width/height transitions.
// The background is BlobGraphic (pure-CSS floating blobs), also dependency-free.
//
// The onboarding flow owns the current step and passes the per-step dimensions;
// changing width/height/panelHeight animates to the next value.

import type { CSSProperties, ReactNode } from "react";
import BlobGraphic from "./BlobGraphic";
import { Zip } from "@/components/zip/Zip";
import "./AnimatedZofNeutralPanel.css";

// Fixed card width — the flow only varies
// height/panelHeight per step, so these never needed to be props.
const CARD_WIDTH = 500;

export interface AnimatedZofNeutralPanelProps {
  /** Fixed outer card height in px. Ignored when `autoHeight` is set. */
  height?: number;
  /** Animated pixel panel (canvas) height in px. */
  panelHeight?: number;
  /** Size the card to its content instead of `height` (panel stays fixed). */
  autoHeight?: boolean;
  /** Center the logo in the panel instead of pinning it near the top. */
  centeredLogo?: boolean;
  /** Use this server's name and optional artwork on its auth pages. */
  branding?: { name: string; logo: ReactNode };
  /** Collapsed flavor: content centered in the band, replacing the logo (e.g. a
   *  harness-icon row). When set, the logo is not rendered. */
  bandContent?: ReactNode;
  /** Maximally-contracted panel (the server list): fade the panel to transparent
   *  with a top-anchored gradient mask, matching the design handoff. */
  contracted?: boolean;
  /** Card body rendered below the panel (the current onboarding step). */
  children?: ReactNode;
}

export function AnimatedZofNeutralPanel({
  height = 560,
  panelHeight = 308,
  autoHeight = false,
  centeredLogo = false,
  branding,
  bandContent,
  contracted = false,
  children,
}: AnimatedZofNeutralPanelProps) {
  const panelContent = bandContent ?? branding?.logo;
  // Top-anchored fade to transparent for the contracted (server-list) panel.
  const maskStyle: CSSProperties = contracted
    ? { maskImage: "linear-gradient(black 0px, black 4px, transparent 100%)" }
    : {};
  return (
    <section
      className={`zof-neutral-card${autoHeight ? " zof-neutral-card--auto" : ""}`}
      style={{ width: CARD_WIDTH, ...(autoHeight ? {} : { height }) }}
      aria-label={`${branding?.name ?? "Zof Neutral"} onboarding`}
    >
      <div className="zof-neutral-animated-panel" style={{ height: panelHeight, ...maskStyle }}>
        {!branding?.logo && <BlobGraphic />}

        {panelContent != null ? (
          <div className="zof-neutral-panel-band-content">{panelContent}</div>
        ) : (
          <div
            className={`zof-neutral-panel-logo${centeredLogo ? " zof-neutral-panel-logo--centered" : ""}`}
          >
            <Zip scene="welcome" size={120} pointAngle={90} />
          </div>
        )}
      </div>

      {children != null && <div className="zof-neutral-card-body">{children}</div>}
    </section>
  );
}

export default AnimatedZofNeutralPanel;
