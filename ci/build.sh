# Replay the new layout on $BEFORE with the rules from $SOURCE; leaves tree.tar for the other jobs.
set -euo pipefail
cd work; url="https://github.com/$GITHUB_REPOSITORY.git"; git fetch -q --depth 1 "$url" "$SOURCE"; S=$(git rev-parse FETCH_HEAD)
pnpm install --silent --frozen-lockfile --ignore-scripts --filter web
cp -R .venv /tmp/venv-bin-src; ln -s /tmp/venv-bin-src/bin /tmp/vb
export VENV_BIN=/tmp/vb PRETTIER="$PWD/web/node_modules/.bin/prettier"
git show "$S:scripts/restructure/replay.sh" > /tmp/replay.sh
bash /tmp/replay.sh HEAD "$S" || [ "${KEEP_GOING:-1}" = 1 ] || exit 1
git log --format='%h %s' -20; git status --short | grep -v '^??' | head || true
git rev-parse HEAD^{tree} > ../tree.sha; git archive -o ../tree.tar HEAD
