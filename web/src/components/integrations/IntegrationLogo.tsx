import atlassian from "@/assets/integrations/atlassian.svg";
import github from "@/assets/integrations/github.svg";
import githubDark from "@/assets/integrations/github-dark.svg";
import linear from "@/assets/integrations/linear.svg";
import notion from "@/assets/integrations/notion.svg";
import notionDark from "@/assets/integrations/notion-dark.svg";
import sentry from "@/assets/integrations/sentry.svg";
import sentryDark from "@/assets/integrations/sentry-dark.svg";
import slack from "@/assets/integrations/slack.svg";
import { cn } from "@/lib/utils";

interface BrandLogo {
  src: string;
  /** The brand's white mark, for brands whose own color is too dark to read on dark surfaces. */
  dark?: string;
}

const LOGOS: Readonly<Record<string, BrandLogo>> = {
  atlassian: { src: atlassian },
  github: { src: github, dark: githubDark },
  linear: { src: linear },
  notion: { src: notion, dark: notionDark },
  sentry: { src: sentry, dark: sentryDark },
  slack: { src: slack },
};

const SIZES = {
  sm: { tile: "size-6 rounded-md", mark: "size-3.5", letter: "text-xs" },
  md: { tile: "size-9 rounded-lg", mark: "size-5", letter: "text-sm" },
  lg: { tile: "size-11 rounded-lg", mark: "size-6", letter: "text-sm" },
} as const;

export function integrationLogo(templateId: string | null | undefined): BrandLogo | undefined {
  return templateId && Object.hasOwn(LOGOS, templateId) ? LOGOS[templateId] : undefined;
}

/** A ready-made app's logo in its brand colors, or the title's first letter for anything else. */
export function IntegrationLogo({
  templateId,
  title,
  size = "md",
}: {
  templateId: string | null | undefined;
  title: string;
  size?: keyof typeof SIZES;
}) {
  const logo = integrationLogo(templateId);
  const letter = title.trim().charAt(0).toUpperCase() || "?";
  const classes = SIZES[size];
  const mark = cn("object-contain", classes.mark);
  return (
    <span
      aria-hidden
      data-integration-logo={logo ? templateId : "letter"}
      className={cn(
        "flex shrink-0 items-center justify-center border border-border bg-muted",
        classes.tile,
      )}
    >
      {logo ? (
        <>
          <img src={logo.src} alt="" className={cn(mark, logo.dark && "dark:hidden")} />
          {logo.dark && <img src={logo.dark} alt="" className={cn(mark, "hidden dark:block")} />}
        </>
      ) : (
        <span className={cn("font-semibold text-muted-foreground", classes.letter)}>{letter}</span>
      )}
    </span>
  );
}
