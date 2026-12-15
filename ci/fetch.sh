# fetch.sh <before|after>: put that side's tree in $GITHUB_WORKSPACE/work. "after" is a commit, or the bundle the build job made.
set -euo pipefail
mkdir work; cd work; git init -q .; git config user.name t; git config user.email t@example.invalid
url="https://github.com/$GITHUB_REPOSITORY.git"
if [ "$1" = before ]; then git fetch -q --depth 1 "$url" "$BEFORE"; git checkout -q FETCH_HEAD
elif [ -n "$AFTER" ]; then git fetch -q --depth 1 "$url" "$AFTER"; git checkout -q FETCH_HEAD
else tar xf ../tree/tree.tar; git add -A -f; git commit -qm tree; fi
git log -1 --format='tree %T commit %H'
