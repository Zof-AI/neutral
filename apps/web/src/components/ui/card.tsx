import * as React from "react";

import { cn } from "@/lib/utils";

// `bg-(--card)`, not `bg-card`: the dark glass rule in index.css borders every `.bg-card`.
export const CARD_SURFACE = "rounded-[var(--radius-card)] bg-(--card) text-card-foreground";

function Card({
  className,
  size = "default",
  ...props
}: React.ComponentProps<"div"> & { size?: "default" | "sm" }) {
  return (
    <div
      data-slot="card"
      data-size={size}
      className={cn(
        CARD_SURFACE,
        "group/card flex flex-col gap-4 overflow-hidden py-4 text-ui has-data-[slot=card-footer]:pb-0 has-[>img:first-child]:pt-0 data-[size=sm]:gap-3 data-[size=sm]:py-3 data-[size=sm]:has-data-[slot=card-footer]:pb-0 *:[img:first-child]:rounded-t-[var(--radius-card)] *:[img:last-child]:rounded-b-[var(--radius-card)]",
        className,
      )}
      {...props}
    />
  );
}

function CardHeader({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="card-header"
      className={cn(
        "group/card-header @container/card-header grid auto-rows-min items-start gap-1 rounded-t-[var(--radius-card)] px-4 group-data-[size=sm]/card:px-3 has-data-[slot=card-action]:grid-cols-[1fr_auto] has-data-[slot=card-description]:grid-rows-[auto_auto] [.border-b]:pb-4 group-data-[size=sm]/card:[.border-b]:pb-3",
        className,
      )}
      {...props}
    />
  );
}

function CardTitle({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="card-title"
      className={cn(
        "font-heading text-ui leading-snug font-medium group-data-[size=sm]/card:text-ui",
        className,
      )}
      {...props}
    />
  );
}

function CardDescription({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="card-description"
      className={cn("text-ui text-muted-foreground", className)}
      {...props}
    />
  );
}

function CardAction({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="card-action"
      className={cn("col-start-2 row-span-2 row-start-1 self-start justify-self-end", className)}
      {...props}
    />
  );
}

function CardContent({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="card-content"
      className={cn("px-4 group-data-[size=sm]/card:px-3", className)}
      {...props}
    />
  );
}

function CardFooter({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="card-footer"
      className={cn(
        "flex items-center rounded-b-[var(--radius-card)] border-t bg-muted/50 p-4 group-data-[size=sm]/card:p-3",
        className,
      )}
      {...props}
    />
  );
}

const TILE = cn(
  CARD_SURFACE,
  "flex w-full min-w-0 flex-col items-start gap-2.5 px-(--density-card-x) py-(--density-card-y) text-left",
);
const TILE_INTERACTIVE =
  "cursor-pointer transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background";

type CardTileContent = {
  icon: React.ReactNode;
  title: React.ReactNode;
  description?: React.ReactNode;
  /** A label for the tile's own action, such as "Learn more"; never a second control. */
  pill?: React.ReactNode;
  /** A short status beside the pill, such as "Ready"; text only, never a control. */
  badge?: React.ReactNode;
  badgeTone?: "positive" | "neutral";
  /** Extra lines under the title, such as a status badge. */
  children?: React.ReactNode;
  className?: string;
  "data-testid"?: string;
};

type CardTileProps = CardTileContent &
  (
    | { href: string; target?: string; rel?: string; onClick?: never }
    | { onClick: () => void; href?: never; target?: never; rel?: never }
    | { href?: undefined; onClick?: undefined; target?: never; rel?: never }
  );

function CardTileBody({
  icon,
  title,
  description,
  pill,
  badge,
  badgeTone = "neutral",
  children,
}: CardTileContent) {
  return (
    <>
      <span className="mb-1.5 flex w-full items-center justify-between gap-3">
        <span className="flex size-[22px] shrink-0 items-center justify-center text-foreground [&_svg]:size-5">
          {icon}
        </span>
        {(badge || pill) && (
          <span className="flex shrink-0 items-center gap-2">
            {badge && (
              <span
                data-slot="card-badge"
                data-tone={badgeTone}
                // Tinted, not bg-muted: the tile itself turns bg-muted on hover.
                className={cn(
                  "rounded-full px-2.5 py-1 text-xs leading-none font-medium whitespace-nowrap",
                  badgeTone === "positive"
                    ? "bg-success/12 text-success"
                    : "bg-foreground/[0.07] text-muted-foreground",
                )}
              >
                {badge}
              </span>
            )}
            {pill && (
              <span
                data-slot="card-pill"
                className="rounded-full border border-border px-3.5 py-1.5 text-sm leading-none font-medium text-foreground"
              >
                {pill}
              </span>
            )}
          </span>
        )}
      </span>
      <span
        data-slot="card-title"
        className="text-[calc(var(--text-ui)+1px)] leading-snug font-medium text-foreground"
      >
        {title}
      </span>
      {children}
      {description && (
        // The clamp is visual only: the full text stays in the accessible name, and in the tooltip.
        <span
          data-slot="card-description"
          title={typeof description === "string" ? description : undefined}
          className="line-clamp-3 text-ui leading-[1.45] text-muted-foreground"
        >
          {description}
        </span>
      )}
    </>
  );
}

/** A whole-tile link or button (never nested controls): icon and pill, title, two-line description. */
function CardTile(props: CardTileProps) {
  const body = <CardTileBody {...props} />;
  const testId = props["data-testid"];
  if (props.href !== undefined) {
    return (
      <a
        href={props.href}
        target={props.target}
        rel={props.rel}
        data-slot="card-tile"
        data-testid={testId}
        className={cn(TILE, TILE_INTERACTIVE, props.className)}
      >
        {body}
      </a>
    );
  }
  if (props.onClick) {
    return (
      <button
        type="button"
        onClick={props.onClick}
        data-slot="card-tile"
        data-testid={testId}
        className={cn(TILE, TILE_INTERACTIVE, props.className)}
      >
        {body}
      </button>
    );
  }
  return (
    <div data-slot="card-tile" data-testid={testId} className={cn(TILE, props.className)}>
      {body}
    </div>
  );
}

export {
  Card,
  CardHeader,
  CardFooter,
  CardTitle,
  CardAction,
  CardDescription,
  CardContent,
  CardTile,
};
