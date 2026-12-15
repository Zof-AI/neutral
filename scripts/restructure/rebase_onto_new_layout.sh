#!/usr/bin/env bash
# Carry a branch made on the old layout onto the new one, on a new branch <branch>-relayout.
# Usage: rebase_onto_new_layout.sh <branch> [pre-move-ref] [move-ref]
set -euo pipefail

branch="${1:?usage: rebase_onto_new_layout.sh <branch> [pre-move-ref] [move-ref]}"
pre_move="${2:-restructure/pre-move}"
move="${3:-restructure/move}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
map=(python3 "$here/move_map.py" --rules "$here/rules.toml" --refs "$here/refs.toml")

python3 -c 'import tomllib' 2>/dev/null || { echo "python3 must be 3.11 or newer: activate .venv first" >&2; exit 1; }
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "working tree is dirty: commit or stash first" >&2
  exit 1
fi
for ref in "$branch" "$pre_move" "$move"; do
  git rev-parse --verify --quiet "$ref^{commit}" >/dev/null || { echo "unknown ref: $ref" >&2; exit 1; }
done

start="$(git symbolic-ref --quiet --short HEAD || echo "--detach $(git rev-parse HEAD)")"

# A rerun after resolving conflicts continues on the same copy.
target="${branch%-relayout}-relayout"
if [ "$branch" = "$target" ]; then git switch "$target"; else git switch -c "$target" "$branch"; fi

# Ordinary conflicts first, while paths still match the branch.
if ! git merge --no-edit "$pre_move"; then
  # The old layout may not have this script, so the rerun has to start from where it does.
  cat >&2 <<EOF
Resolve the conflicts with $pre_move and commit. Then run:
  git switch $start
  bash scripts/restructure/rebase_onto_new_layout.sh $target $pre_move $move
EOF
  exit 1
fi

# Files the branch added (relative to the pre-move tree) that git cannot place by rename detection.
added="$(git diff --name-only --diff-filter=A "$pre_move" HEAD)"

git -c merge.renameLimit=20000 -c diff.renameLimit=20000 -c merge.directoryRenames=true \
  merge --no-edit -X find-renames=90% "$move" || true

if [ -n "$(git diff --name-only --diff-filter=U)" ]; then
  echo "conflicts left after the layout merge:"
  git diff --name-only --diff-filter=U
fi

# Modules also moved inside the package; the table of those moves is only there after the merge.
group=(python3 "$here/group.py")
table=packages/neutral/src/zof_neutral/_moved_modules.py
moved=0
placed=()
while IFS= read -r old; do
  [ -n "$old" ] && [ -e "$old" ] || continue
  case "$old" in apps/* | packages/*) continue ;; esac
  new="$("${map[@]}" map-path "$old" 2>/dev/null || true)"
  if [ -n "$new" ] && [ -f "$table" ]; then new="$("${group[@]}" --place "$new")"; fi
  if [ -z "$new" ]; then
    echo "unmapped: $old"
  elif [ "$new" != "$old" ] && [ ! -e "$new" ]; then
    mkdir -p "$(dirname "$new")"
    git mv "$old" "$new"
    placed+=("$new")
    moved=$((moved + 1))
  fi
done <<<"$added"
echo "relocated $moved added files"

"${map[@]}" refs --apply --only-changed-files "$move" || true
if [ -f "$table" ]; then
  changed=()
  while IFS= read -r file; do [ -f "$file" ] && changed+=("$file"); done < <(git diff --name-only "$move")
  if [ "${#changed[@]}" -gt 0 ]; then
    "${group[@]}" --carry "${changed[@]}" --added ${placed[@]+"${placed[@]}"} || true
  fi
fi

echo "lines on this branch that still name old paths:"
git diff "$move" -- . ':!scripts/restructure' | grep -nE '^\+.*(^|[^/A-Za-z_])(web/|sdks/|integrations/|editors/|designs/|feature-map/|specs/)' || echo "  none"

cat <<EOF

Next:
  1. resolve anything listed above and commit on $target;
  2. git merge origin/dev;
  3. uv sync --extra all --group dev   (pip editable install: pip install -e . again; the old install points at the old root);
  4. run the gates.
EOF
