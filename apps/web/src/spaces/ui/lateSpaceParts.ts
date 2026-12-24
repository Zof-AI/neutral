// The parts of a space's tab that load when first shown, so people without spaces never do.
import { latePart } from "@/components/latePart";
import { endSpaceOpening } from "@/lib/spaceRailTabs";

export const SpaceView = latePart(() => import("./SpaceView").then((m) => m.SpaceView), {
  name: "the space",
  // The opening screen covers the page until the space's frame starts, which now it won't.
  onFailed: ({ space }) => endSpaceOpening(space.id),
});

export const SpaceTemplatesSection = latePart(
  () => import("./SpaceTemplateGallery").then((m) => m.SpaceTemplatesSection),
  { name: "the templates" },
);
