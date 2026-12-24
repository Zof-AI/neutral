// Apart from the review model, whose diff library loads only with a review.

/** Whether test files are shown, skipped, or the only ones shown. */
export type DiffTestFileView = "all" | "skipTests" | "onlyTests";

export interface DiffReviewFilters {
  testFileView: DiffTestFileView;
  showGeneratedFiles: boolean;
  /** Whether files marked viewed stay listed. */
  showViewedFiles: boolean;
  /** Languages to show; null shows every language. */
  selectedLanguages: readonly string[] | null;
  /** Shows only the files the reader owns; applies only while some file is owned. */
  ownedFilesOnly: boolean;
}

export const DEFAULT_DIFF_REVIEW_FILTERS: DiffReviewFilters = {
  testFileView: "all",
  showGeneratedFiles: true,
  showViewedFiles: true,
  selectedLanguages: null,
  ownedFilesOnly: false,
};

/** Whether any filter hides files. */
export function hasActiveFilters(filters: DiffReviewFilters): boolean {
  return (
    filters.selectedLanguages !== null ||
    filters.testFileView !== "all" ||
    !filters.showGeneratedFiles ||
    !filters.showViewedFiles ||
    filters.ownedFilesOnly
  );
}
