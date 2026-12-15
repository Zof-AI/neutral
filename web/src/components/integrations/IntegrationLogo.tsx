import atlassian from "@/assets/integrations/atlassian.svg";
import github from "@/assets/integrations/github.svg";
import linear from "@/assets/integrations/linear.svg";
import notion from "@/assets/integrations/notion.svg";
import sentry from "@/assets/integrations/sentry.svg";
import slack from "@/assets/integrations/slack.svg";
import { cn } from "@/lib/utils";

// Simple Icons marks (CC0), drawn as a mask in the text color so they suit light and dark.
const LOGOS: Readonly<Record<string, string>> = {
  atlassian,
  github,
  linear,
  notion,
  sentry,
  slack,
};

export function integrationLogo(templateId: string | null | undefined): string | undefined {
  return templateId && Object.hasOwn(LOGOS, templateId) ? LOGOS[templateId] : undefined;
}

/** A logo tile for a ready-made app, or the title's first letter for anything else. */
export function IntegrationLogo({
  templateId,
  title,
  size = "md",
}: {
  templateId: string | null | undefined;
  title: string;
  size?: "md" | "lg";
}) {
  const logo = integrationLogo(templateId);
  const letter = title.trim().charAt(0).toUpperCase() || "?";
  return (
    <span
      aria-hidden
      data-integration-logo={logo ? templateId : "letter"}
      className={cn(
        "flex shrink-0 items-center justify-center rounded-lg border border-border bg-muted text-foreground",
        size === "lg" ? "size-11" : "size-9",
      )}
    >
      {logo ? (
        <span
          className={cn("bg-current", size === "lg" ? "size-6" : "size-5")}
          style={{
            maskImage: `url("${logo}")`,
            WebkitMaskImage: `url("${logo}")`,
            maskRepeat: "no-repeat",
            WebkitMaskRepeat: "no-repeat",
            maskSize: "contain",
            WebkitMaskSize: "contain",
            maskPosition: "center",
            WebkitMaskPosition: "center",
          }}
        />
      ) : (
        <span className="text-sm font-semibold text-muted-foreground">{letter}</span>
      )}
    </span>
  );
}
