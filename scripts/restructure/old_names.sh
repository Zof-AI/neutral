#!/usr/bin/env bash
# Replay the old-names rename on the current commit, formatted, as one local commit.
# VENV_BIN holds ruff; PRETTIER is the web app's prettier (as for replay.sh).
set -euo pipefail
: "${VENV_BIN:?set VENV_BIN to the folder holding ruff}" "${PRETTIER:?set PRETTIER to the prettier command}"
cd "$(git rev-parse --show-toplevel)"
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "dirty checkout" >&2; exit 1; }
python3 scripts/restructure/old_names.py apply
# Longer names push some lines past the limit; format only what the rename touched.
git diff --cached --name-only --diff-filter=AMR -- '*.py' | xargs -r "$VENV_BIN/ruff" format --force-exclude -q
git diff --cached --name-only --diff-filter=AMR -- 'apps/web/*.ts' 'apps/web/*.tsx' | sed 's#^apps/web/##' |
  (cd apps/web && xargs -r $PRETTIER --write >/dev/null)
git diff --cached --name-only --diff-filter=AMR -- 'apps/desktop/*.js' |
  xargs -r $PRETTIER --config apps/web/.prettierrc.json --write >/dev/null
git add -u
git commit -q --no-verify -s -m "refactor: drop the forked project's names from code identifiers and modules"
git log -1 --format='%h %s'
