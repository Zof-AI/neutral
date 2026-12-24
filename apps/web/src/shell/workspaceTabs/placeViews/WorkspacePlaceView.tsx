// The body of a Files, Changes or pull request tab in the workspace sidebar. Each
// renders its view from the tab's place and turns clicks inside it into in-tab steps
// (onNavigate) or opens elsewhere (onOpen), so Back returns and the tab's title always
// follows what it shows.

import { SearchIcon } from "lucide-react";
import { lazy, Suspense, useCallback, useMemo } from "react";

import { Button } from "@/components/ui/button";
import { CompactShortcutKeys } from "@/components/ui/kbd";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { type AnyBlock, turnChangesIn } from "@/lib/blocks";
import { turnScopes } from "@/lib/turnScopes";
import { cn } from "@/lib/utils";
import { useRoomHasAgentCopies } from "@/hooks/useRoomHasAgentCopies";
import { shortcutKeys } from "@/lib/shortcuts/registry";
import { useChatStore } from "@/store/chatStore";
import { requestFileFinder, useFileFinderAvailable } from "@/store/fileFinder";
import { useShowIgnoredFiles, writeShowIgnoredFiles } from "@/lib/filesTreeIgnoredPreferences";
import type { ChangedSort } from "@/lib/changedSort";
import type { CommentSelectionRequest } from "@/shell/commentSelectionHandoff";
import { useFilesTreePageCommands } from "@/shell/fileTree/useFilesTreePageCommands";
import { useFilesTreeShowRequests } from "@/shell/fileTree/treeRoot";
import { isFilePositionPending } from "@/shell/filePositionState";
import type { FilePosition } from "@/shell/FileViewerContext";
import { PullRequestPanel } from "@/shell/lateWorkspaceParts";
import { useIdlePreload } from "@/components/latePart";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { useTabsSidebar } from "@/shell/useTabsSidebar";
import { ReviewFilterMemoryScope } from "@/components/diff-review/reviewFilterMemory";

import type { OpenOptions } from "../planOpen";
import type { TabLanding } from "../workspaceTabsStore";
import {
  WORKSPACE_SIDEBAR_LAYOUT,
  WorkspaceSidebarLayout,
  WorkspaceSidebarPinButton,
  WorkspaceSidebarToggle,
  useWorkspaceSidebarWidth,
  useWorkspaceSidebar,
} from "../WorkspaceSidebarLayout";
import type { LineRange, WorkspaceLink, WorkspacePlace } from "../workspacePlace";
import {
  changedFileViewed,
  changesComparisonShown,
  changesDefaultComparison,
  changesFileInNewTab,
  changesOverview,
  fileTabFileChosen,
  fileViewDiffRequested,
  allPullRequestsChosen,
  pullRequestChosen,
  pullRequestSectionChosen,
  shownPullRequestPlace,
  treeFileChosen,
  unshownPullRequestParts,
  type ChangesPlace,
  type FilesPlace,
  type PlaceViewAction,
  type PullRequestPlace,
} from "./placeViewActions";
import { FILES_TREE_PINNED_MIN_PAGE_WIDTH, FILES_TREE_WIDTH } from "./filesTreeWidth";
import { FilesPageTree } from "./FilesPageTree";
import { useFilesTreeOptionCommands } from "./filesTreeOptions";
import type { FilesPageLeaveGuard } from "./FilesPageViewer";
import { FilesPageViewer, PullRequestPageBody } from "./latePlaceViews";
import {
  HIDE_FILES_TREE_LABEL,
  SHOW_FILES_TREE_LABEL,
  useFilesTreeToggleCommand,
} from "./useFilesTreeToggleCommand";

// Loaded only with Pull Requests v2 on, so the new page's code never reaches a client without it.
const RoutedPullRequestPlaceView = lazy(() => import("./RoutedPullRequestPlaceView"));

// Loaded only where the Diffs tab setting picks Changes review, with the review it shares.
const TurnDiffReview = lazy(() =>
  import("@/shell/TurnDiffReview").then((module) => ({ default: module.TurnDiffReview })),
);
const RoomWorkView = lazy(() =>
  import("@/shell/RoomWorkView").then((module) => ({ default: module.RoomWorkView })),
);
const ChangesReview = lazy(() =>
  import("@/shell/ChangesReview").then((module) => ({ default: module.ChangesReview })),
);

/** Changed-file list settings the sidebar keeps, shared with the Classic panels. */
export interface PlaceViewFileSettings {
  sort: ChangedSort;
  onSortChange: (sort: ChangedSort) => void;
  showHidden: boolean;
  onShowHiddenChange: (showHidden: boolean) => void;
  permissionLevel?: number | null;
}

export interface WorkspacePlaceViewProps {
  conversationId: string;
  /** The tab showing this place. */
  tabId: string;
  place: FilesPlace | ChangesPlace | PullRequestPlace;
  /** How the tab last landed on `place`, by a step, a link or an open. */
  landing?: TabLanding;
  /**
   * This is a Files tab, which browses with its tree; a session can have several. Other file
   * tabs show just their file, so a tree click can't land in a different tab.
   */
  filesTab: boolean;
  /** The tab is selected and the sidebar is open. */
  active: boolean;
  /** Whether app-wide shortcuts and ⌘K rows act here, as the panel's keyboard target. */
  keyboardTarget?: boolean;
  /** Move this tab to `place`: a step in its history, or a correction with `replace`. */
  onNavigate: (place: WorkspacePlace, options: { replace: boolean }) => void;
  /** Open a place elsewhere through the tab store's open rules. */
  onOpen: (link: WorkspaceLink, options: OpenOptions) => void;
  /** Open a file to start a comment on a selection made here, such as in the Changes review. */
  onCommentOnFile?: (request: CommentSelectionRequest) => void;
  files: PlaceViewFileSettings;
  /** A citation's position for a file, which the tab's request gives; else the place's line. */
  position?: FilePosition;
  /** A selection to start a comment on in the file this shows. */
  commentSelection?: CommentSelectionRequest;
  /** Registers the question the tab asks before it leaves a file's unsaved edits. */
  registerLeaveGuard?: (guard: FilesPageLeaveGuard) => () => void;
}

/** Places this view renders; the sidebar renders the others itself. */
export function isPlaceViewPlace(place: WorkspacePlace): place is WorkspacePlaceViewProps["place"] {
  return (
    place.kind === "files" ||
    place.kind === "changes" ||
    place.kind === "pulls" ||
    place.kind === "pull"
  );
}

function useRunAction(
  onNavigate: WorkspacePlaceViewProps["onNavigate"],
  onOpen: WorkspacePlaceViewProps["onOpen"],
) {
  return useCallback(
    (action: PlaceViewAction) => {
      if (action.type === "navigate") onNavigate(action.place, { replace: action.replace });
      else if (action.type === "open") onOpen(action.link, action.options);
    },
    [onNavigate, onOpen],
  );
}

/** Remembers, per device, whether the Files tab docks its tree. */
const FILES_TREE_VISIBLE_STORAGE_KEY = "zof-neutral:files-tree-visible";
/** The same for a file tab, opened on one file, which starts without the tree. */
const FILE_TAB_TREE_VISIBLE_STORAGE_KEY = "zof-neutral:file-tab-tree-visible";

// The tree stays beside the open file wherever it fits; unpinning or hiding it is remembered.
const FILES_TREE_PIN = { minWidth: FILES_TREE_PINNED_MIN_PAGE_WIDTH, pinnedByDefault: true };
const PIN_FILES_TREE_LABEL = "Pin Files tree";
const UNPIN_FILES_TREE_LABEL = "Unpin Files tree";

/** One position object per line range, so the viewer reveals a citation once. */
function usePosition(line: LineRange | undefined): FilePosition | undefined {
  const start = line?.start;
  const end = line?.end;
  const column = line?.column;
  return useMemo(
    () =>
      start === undefined
        ? undefined
        : {
            line: start,
            ...(end !== undefined ? { endLine: end } : {}),
            ...(column !== undefined ? { column } : {}),
          },
    [start, end, column],
  );
}

export function WorkspacePlaceView(props: WorkspacePlaceViewProps) {
  // With Pull Requests v2, each tab's reviews keep their filters as the tab moves away and back.
  const filterMemoryScope = usePullRequestsV2()
    ? `${props.conversationId}\u0000${props.tabId}`
    : null;
  return (
    <ReviewFilterMemoryScope.Provider value={filterMemoryScope}>
      <PlaceView {...props} />
    </ReviewFilterMemoryScope.Provider>
  );
}

function PlaceView(props: WorkspacePlaceViewProps) {
  switch (props.place.kind) {
    case "files":
      return <FilesPlaceView {...props} place={props.place} />;
    case "changes":
      return <ChangesPlaceView {...props} place={props.place} />;
    default:
      return <PullRequestPlaceView {...props} place={props.place} />;
  }
}

/**
 * The new PR page with Pull Requests v2 on, where the session's route serves the PR methods;
 * else the classic one. Neither shows while the route is asked, so nothing flashes.
 */
function PullRequestPlaceView(props: WorkspacePlaceViewProps & { place: PullRequestPlace }) {
  if (!usePullRequestsV2()) return <ClassicPullRequestPlaceView {...props} />;
  const pending = (
    <div className="flex min-h-0 flex-1" data-testid="workspace-pull-request-place" />
  );
  return (
    <Suspense fallback={pending}>
      <RoutedPullRequestPlaceView
        {...props}
        classic={ClassicPullRequestPlaceView}
        pending={pending}
      />
    </Suspense>
  );
}

function FilesPlaceView({
  conversationId,
  tabId,
  place,
  active,
  onNavigate,
  onOpen,
  files,
  position,
  commentSelection,
  onCommentOnFile,
  registerLeaveGuard,
  filesTab,
  keyboardTarget = true,
}: WorkspacePlaceViewProps & { place: FilesPlace }) {
  // A visible place shows its file; only the keyboard target's answers its chords and ⌘K rows.
  const commandsActive = active && keyboardTarget;
  const run = useRunAction(onNavigate, onOpen);
  const placePosition = usePosition(place.line);
  const shownPosition = position ?? placePosition;
  // Pinning ships with the tabs sidebar; without it the tree docks only on a wide page.
  const pinnable = useTabsSidebar();
  // Most visits to the tree open a file next.
  useIdlePreload(FilesPageViewer.preload, active);
  // With no file open, the tree always shows, and a narrow Files tab is the tree itself.
  const tree = useWorkspaceSidebar(
    filesTab ? FILES_TREE_VISIBLE_STORAGE_KEY : FILE_TAB_TREE_VISIBLE_STORAGE_KEY,
    {
      alwaysShown: place.path === undefined,
      // With the tabs sidebar a file tab keeps the tree beside it until the person hides it.
      hiddenByDefault: !filesTab && !pinnable,
      pin: pinnable ? FILES_TREE_PIN : undefined,
    },
  );
  const treeWidth = useWorkspaceSidebarWidth(tree, FILES_TREE_WIDTH);
  useFilesTreeToggleCommand(tree, commandsActive && !tree.alwaysShown);
  const goToFileKeys = shortcutKeys("palette.files");
  const fileFinderAvailable = useFileFinderAvailable(conversationId);
  // ⌘K reveals the file and roots the tree from here, so both stay while it is hidden.
  useFilesTreePageCommands({
    conversationId,
    activePath: place.path ?? null,
    showHidden: files.showHidden,
    enabled: commandsActive,
  });
  useFilesTreeShowRequests(active ? conversationId : undefined, tree.show);
  // Git-ignored files are a per-device choice of the Files tree, beside the panel's settings.
  const showIgnored = useShowIgnoredFiles();
  const treeOptions = { ...files, showIgnored, onShowIgnoredChange: writeShowIgnoredFiles };
  useFilesTreeOptionCommands(treeOptions, commandsActive);
  // Every Files place, the Files tab or a file tab, shows the same tree beside its file; the
  // tree's options sit in its own header.
  const treeToggle = (
    <WorkspaceSidebarToggle
      state={tree}
      showLabel={SHOW_FILES_TREE_LABEL}
      hideLabel={HIDE_FILES_TREE_LABEL}
    />
  );
  // A file picked in the tree or the breadcrumbs: a file tab steps to it, the Files tab opens it.
  const openPickedFile = (path: string, options?: { newTab?: boolean }) =>
    run(
      filesTab || options?.newTab
        ? treeFileChosen(path, { newTab: options?.newTab, tabId })
        : fileTabFileChosen(place, path),
    );
  return (
    <WorkspaceSidebarLayout
      data-testid="workspace-files-place"
      state={tree}
      resize={treeWidth}
      sidebarLabel="Workspace files"
      sidebar={
        <FilesPageTree
          conversationId={conversationId}
          active={active}
          commandsActive={commandsActive}
          activePath={place.path}
          sort={files.sort}
          onSortChange={files.onSortChange}
          showHidden={files.showHidden}
          onShowHiddenChange={files.onShowHiddenChange}
          showIgnored={showIgnored}
          onShowIgnoredChange={writeShowIgnoredFiles}
          onFileSelect={(path, options) => {
            tree.dismissPopover();
            openPickedFile(path, options);
          }}
          headerTrailing={
            <WorkspaceSidebarPinButton
              state={tree}
              pinLabel={PIN_FILES_TREE_LABEL}
              unpinLabel={UNPIN_FILES_TREE_LABEL}
            />
          }
        />
      }
    >
      {place.path === undefined ? (
        // The tree's own header is the page's toolbar; a tree across the page leaves no room
        // for anything beside it.
        <div className={cn("flex flex-col bg-background", WORKSPACE_SIDEBAR_LAYOUT.page)}>
          {!tree.fills && (
            <div
              className={cn(
                "flex flex-col items-center justify-center gap-1 px-6 text-center",
                WORKSPACE_SIDEBAR_LAYOUT.content,
              )}
            >
              <p className="text-ui font-medium text-foreground">Open a file</p>
              <p className="text-ui text-muted-foreground">
                Pick a file in the tree, or search for one.
              </p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="mt-2"
                disabled={!fileFinderAvailable}
                onClick={() => requestFileFinder(conversationId)}
              >
                <SearchIcon />
                Go to file
                {goToFileKeys.length > 0 ? <CompactShortcutKeys keys={goToFileKeys} /> : null}
              </Button>
            </div>
          )}
        </div>
      ) : (
        <FilesPageViewer
          key={place.path}
          conversationId={conversationId}
          path={place.path}
          position={shownPosition}
          active={active}
          toolbarTrailing={treeToggle}
          registerLeaveGuard={registerLeaveGuard}
          permissionLevel={files.permissionLevel}
          commentId={place.comment}
          commentSelection={commentSelection}
          onCommentOnFile={onCommentOnFile}
          onOpenComment={(comment) =>
            onNavigate({ kind: "files", path: place.path, comment }, { replace: false })
          }
          onOpenFile={(path) => openPickedFile(path)}
          // A Files tab closes its file back to the tree; another file tab goes to the Files tab
          // used last.
          onClose={() =>
            filesTab
              ? onNavigate({ kind: "files" }, { replace: false })
              : onOpen({ place: { kind: "files" } }, { opener: "user" })
          }
          onShowChanges={() =>
            run(
              fileViewDiffRequested(
                place,
                true,
                place.path!,
                isFilePositionPending(shownPosition) ? shownPosition : undefined,
              ),
            )
          }
        />
      )}
    </WorkspaceSidebarLayout>
  );
}

/** The Changes tab: one turn's changes, a room's work, or every changed file of the session. */
function ChangesPlaceView(props: WorkspacePlaceViewProps & { place: ChangesPlace }) {
  const { place, onNavigate, conversationId, active } = props;
  const room = useRoomHasAgentCopies(conversationId);
  // A link to a comparison still shows it, of the room's own folder.
  const roomWork = room && !place.range && !place.comparison;
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="workspace-changes-place">
      <ChangesScopeBar
        conversationId={props.conversationId}
        turn={place.turn}
        onNavigate={onNavigate}
      />
      {place.turn === undefined ? (
        roomWork ? (
          <Suspense fallback={null}>
            <RoomWorkView room={conversationId} revealPath={place.path} active={active} />
          </Suspense>
        ) : (
          <SessionChangesPlaceView {...props} />
        )
      ) : (
        <TurnChangesPlaceView {...props} turn={place.turn} />
      )}
    </div>
  );
}

const ALL_CHANGES = "all";
const NO_BLOCKS: readonly AnyBlock[] = [];

/** Which changes the tab shows: the session's, or one turn's. Absent where no turn lists any. */
function ChangesScopeBar({
  conversationId,
  turn,
  onNavigate,
}: {
  conversationId: string;
  turn: string | undefined;
  onNavigate: WorkspacePlaceViewProps["onNavigate"];
}) {
  const blocks = useChatStore((state) =>
    state.conversationId === conversationId ? state.blocks : NO_BLOCKS,
  );
  const scopes = useMemo(() => turnScopes(blocks, turn), [blocks, turn]);
  if (scopes.length === 0) return null;
  return (
    <div className="flex shrink-0 items-center border-b border-border px-2 py-1">
      <Select
        value={turn ?? ALL_CHANGES}
        onValueChange={(value) =>
          onNavigate(
            value === ALL_CHANGES ? { kind: "changes" } : { kind: "changes", turn: value },
            { replace: false },
          )
        }
      >
        <SelectTrigger
          aria-label="Changes to show"
          className="h-7 w-auto max-w-full border-0 bg-transparent px-2 shadow-none dark:bg-transparent"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent position="popper" align="start">
          {scopes.map((scope) => (
            <SelectItem key={scope.turn} value={scope.turn}>
              {scope.label}
            </SelectItem>
          ))}
          <SelectItem value={ALL_CHANGES}>All changes</SelectItem>
        </SelectContent>
      </Select>
    </div>
  );
}

function TurnChangesPlaceView({
  conversationId,
  place,
  turn,
  active,
}: WorkspacePlaceViewProps & { place: ChangesPlace; turn: string }) {
  const changes = useChatStore((state) =>
    state.conversationId === conversationId ? turnChangesIn(state.blocks, turn) : null,
  );
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {changes ? (
        <Suspense fallback={null}>
          <TurnDiffReview
            turnId={turn}
            files={changes.files}
            revealPath={place.path}
            active={active}
          />
        </Suspense>
      ) : (
        <p className="px-6 py-8 text-center text-ui text-muted-foreground">
          This turn isn&apos;t loaded in the chat. Scroll up to its reply, then choose View changes.
        </p>
      )}
    </div>
  );
}

function SessionChangesPlaceView({
  conversationId,
  place,
  active,
  onNavigate,
  onOpen,
  onCommentOnFile,
  files,
  position,
  landing,
}: WorkspacePlaceViewProps & { place: ChangesPlace }) {
  const run = useRunAction(onNavigate, onOpen);
  const range = place.range;
  // A link's own request when there is one, so citing a line again reveals it again.
  const linePosition = usePosition(place.line);
  const revealPosition = position ?? linePosition;
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Suspense fallback={null}>
        <ChangesReview
          conversationId={conversationId}
          revealPath={place.path}
          revealPosition={revealPosition}
          requestedRange={
            range ? { base: range.base, head: range.head ?? "Working Copy" } : undefined
          }
          comparison={
            place.comparison ??
            (range ? { kind: "typed", base: range.base, head: range.head ?? "" } : undefined)
          }
          comparisonRoot={place.comparisonRoot ?? null}
          onComparisonShown={(shown, options) => run(changesComparisonShown(place, shown, options))}
          landing={landing}
          active={active}
          sort={files.sort}
          onViewFile={(path) => run(changedFileViewed(path))}
          onShowAllChanges={() => run(changesOverview(place))}
          onShowDefaultComparison={() => run(changesDefaultComparison(place))}
          onCommentOnFile={onCommentOnFile}
          onOpenFileInNewTab={(path, options) => run(changesFileInNewTab(place, path, options))}
        />
      </Suspense>
    </div>
  );
}

function ClassicPullRequestPlaceView({
  conversationId,
  place,
  active,
  onNavigate,
  onOpen,
}: WorkspacePlaceViewProps & { place: PullRequestPlace }) {
  const run = useRunAction(onNavigate, onOpen);
  const unshown = unshownPullRequestParts(place);
  return (
    <div
      className="flex min-h-0 flex-1 flex-col"
      data-testid="workspace-pull-request-place"
      // A two-finger swipe in a sidebar PR tab steps the sidebar's history, as ⌘← / ⌘→ do here.
      data-swipe-history="sidebar"
    >
      {unshown && (
        <div
          role="status"
          className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/50 px-3 py-1.5 text-ui text-muted-foreground"
        >
          <span className="min-w-0 flex-1">{unshown}</span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => onNavigate(shownPullRequestPlace(place), { replace: true })}
          >
            Show what&apos;s here
          </Button>
        </div>
      )}
      {place.kind === "pulls" ? (
        <PullRequestPanel
          conversationId={conversationId}
          active={active}
          onOpenPullRequest={(url, section) => run(pullRequestChosen(url, section))}
        />
      ) : (
        <PullRequestPageBody
          key={place.url}
          conversationId={conversationId}
          prUrl={place.url}
          section={place.view}
          active={active}
          onSectionChange={(section) => run(pullRequestSectionChosen(place, section))}
          onShowAllPullRequests={() => run(allPullRequestsChosen())}
        />
      )}
    </div>
  );
}
