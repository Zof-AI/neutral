#!/usr/bin/env bash
# Build the new layout from any commit that has the layout preparation, as local commits.
# Usage: replay.sh <base> [source]   Run in a clean scratch worktree: it resets the checkout.
# <source> holds the restructure scripts and hand-written files (default: origin/restructure).
# STAGES=0 stops after the folder move. VENV_BIN holds ruff; PRETTIER is the web app's prettier.
set -euo pipefail

base="$(git rev-parse --verify "${1:?usage: replay.sh <base> [source]}^{commit}")"
source_ref="$(git rev-parse --verify "${2:-origin/restructure}^{commit}")"
: "${VENV_BIN:?set VENV_BIN to the folder holding ruff}" "${PRETTIER:?set PRETTIER to the prettier command}"
cd "$(git rev-parse --show-toplevel)"
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "dirty checkout" >&2; exit 1; }

map=(python3 scripts/restructure/move_map.py)
commit() { git commit -q --no-verify -s -m "$1" && git log -1 --format='%h %s'; }
format_changed() {
  git diff --cached --name-only --diff-filter=AMR -- '*.py' '*.pyi' | xargs -r "$VENV_BIN/ruff" check --force-exclude --select I --fix -q || true
  git diff --cached --name-only --diff-filter=AMR -- '*.py' '*.pyi' | xargs -r "$VENV_BIN/ruff" format --force-exclude -q
  # A module that joins a package with a per-file waiver leaves its own noqa unused.
  git diff --cached --name-only --diff-filter=AMR -- '*.py' | xargs -r "$VENV_BIN/ruff" check --force-exclude --fix --fixable RUF100 -q || true
  # Longer paths push strings and comments past the limit, where the formatter can't wrap.
  git diff --cached --name-only --diff-filter=AMR -- '*.py' | xargs -r "$VENV_BIN/ruff" check --force-exclude --select E501 --add-noqa -q
  git add -u
}

git switch -q --detach "$base"
git checkout -q "$source_ref" -- scripts/restructure
commit "chore(restructure): add the layout scripts"

"${map[@]}" check
"${map[@]}" apply | tail -1
commit "refactor(repo): move files to the new layout"

"${map[@]}" refs --apply
"${map[@]}" codemod --from-root dev --to-root scripts.dev
"${map[@]}" check-links --before "$base" --fix | tail -1
"${map[@]}" prose --before "$base"
xargs git checkout -q "$source_ref" -- <scripts/restructure/new_files.txt
python3 scripts/restructure/group.py --reset
python3 scripts/restructure/make_desktop_lint_config.py
$PRETTIER --config apps/web/.prettierrc.json --write apps/desktop/.oxlintrc.json >/dev/null
# Path keys only: re-resolving either lockfile would also change dependency versions.
perl -pi -e 's#editable = "sdks/python-client"#editable = "packages/sdk-python"#g; s#editable = "sdks/ui"#editable = "packages/sdk-ui"#g; s#editable = "integrations/slack"#editable = "packages/slack"#g' uv.lock
perl -pi -e 's#^  web:$#  apps/web:#; s#^  web/electron:$#  apps/desktop:#; s#^  editors/vscode:$#  apps/vscode:#; s#^  sdks/web-extension:$#  packages/web-extension:#; s#link:\.\./\.\./\.\./\.\./sdks/web-extension#link:../../../../packages/web-extension#' pnpm-lock.yaml
git add -A -- apps packages scripts && git add -u
format_changed
commit "refactor(repo): update paths for the new layout"

if [ "${STAGES:-1}" != 0 ]; then
  for stage in scripts/restructure/groups/*.toml; do
    "${map[@]}" labels --out scripts/restructure/stored_labels.txt 2>/dev/null
    "${map[@]}" arith --out scripts/restructure/file_arith.txt 2>/dev/null
    python3 scripts/restructure/group.py "$stage"
    git add -u
    format_changed
    name="$(basename "$stage" .toml)"
    commit "refactor(${name#*-}): group its modules"
  done
fi
"${map[@]}" labels --out scripts/restructure/stored_labels.txt 2>/dev/null
"${map[@]}" arith --out scripts/restructure/file_arith.txt 2>/dev/null
git add -u
git diff --cached --quiet || commit "chore(restructure): refresh the generated lists"
python3 scripts/restructure/group.py --residue
