// How wide the Files tree docked beside a file may be: it keeps its share of the Files page as
// the panel widens, even at full size, and never takes more than about half the page.

import { WIDE_REVIEW_MIN_WIDTH } from "@/components/diff-review/reviewLayout";
import type { PaneWidthSpec } from "@/hooks/useRememberedPaneWidth";
import { readPanelSizePreference } from "@/lib/panelSizePreferences";

export const FILES_TREE_DEFAULT_WIDTH = 256;
export const FILES_TREE_MIN_WIDTH = 160;
/** The narrowest the open file beside a docked tree gets, so its code stays readable. */
export const FILES_VIEWER_MIN_WIDTH = 240;
/** The widest before the page is measured; a measured page's room alone limits it after. */
export const FILES_TREE_MAX_WIDTH = 360;
/** The tree's largest share of the Files page. */
export const FILES_TREE_MAX_SHARE = 0.48;
/** The narrowest Files page the tree docks on; narrower ones open it as a popover. */
export const FILES_TREE_PINNED_MIN_PAGE_WIDTH = FILES_TREE_MIN_WIDTH + FILES_VIEWER_MIN_WIDTH;

export const FILES_TREE_WIDTH: PaneWidthSpec = {
  // The default fits the narrowest page that docks the tree; a pixel width chosen before
  // the tree followed the page becomes its share.
  relative: {
    share: "filesTreeShare",
    referenceWidth: WIDE_REVIEW_MIN_WIDTH,
    legacyWidth: () => readPanelSizePreference("filesTreeWidthPx"),
  },
  defaultWidth: FILES_TREE_DEFAULT_WIDTH,
  minWidth: FILES_TREE_MIN_WIDTH,
  maxWidth: FILES_TREE_MAX_WIDTH,
  roomIn: (pageWidth) =>
    Math.min(Math.floor(pageWidth * FILES_TREE_MAX_SHARE), pageWidth - FILES_VIEWER_MIN_WIDTH),
  // A tab gone full size widens the tree in proportion, rather than stopping at a fixed width.
  growsWithRoom: true,
  // The tree docks at the page's right, so its handle is its left edge.
  anchor: "right",
  label: "Resize the file tree",
  keyboardStep: 16,
};
