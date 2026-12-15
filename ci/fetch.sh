# fetch.sh <before|after> [dir]: that side's tree. "after" is a commit, or the one the build job made.
set -euo pipefail
d=${2:-work}; mkdir "$d"; cd "$d"; git init -q .; git config user.name t; git config user.email t@example.invalid
url="https://github.com/$GITHUB_REPOSITORY.git"
if [ "$1" = before ]; then git fetch -q --depth 1 "$url" "$BEFORE"; git checkout -q FETCH_HEAD
elif [ -n "$AFTER" ]; then git fetch -q --depth 1 "$url" "$AFTER"; git checkout -q FETCH_HEAD
else tar xf ../tree/tree.tar; git add -A -f; git commit -qm tree; test "$(git rev-parse HEAD^{tree})" = "$(cat ../tree/tree.sha)"; fi
git log -1 --format='tree %T commit %H'
