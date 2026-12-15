# Replay the new layout on $BEFORE with the rules from $SOURCE; leaves tree.tar for the other jobs.
set -euo pipefail
cd work; url="https://github.com/$GITHUB_REPOSITORY.git"; git fetch -q --depth 1 "$url" "$SOURCE"; S=$(git rev-parse FETCH_HEAD)
V=$(grep -oE '"?prettier"?: *"[^"]+"' web/package.json | grep -oE '[0-9][0-9.]+'); npm install --silent --prefix /tmp/pt "prettier@$V"
cp -R .venv /tmp/venv-bin-src; ln -s /tmp/venv-bin-src/bin /tmp/vb
export VENV_BIN=/tmp/vb PRETTIER=/tmp/pt/node_modules/.bin/prettier
git show "$S:scripts/restructure/replay.sh" > /tmp/replay.sh
bash /tmp/replay.sh HEAD "$S" || echo "REPLAY exit=$?"
git log --format='REPLAY %h %s' -20
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "replay stopped half way"; exit 1; }
last=$(ls scripts/restructure/groups/*.toml | tail -1 | sed -E 's#.*/[0-9]+-(.*)\.toml#\1#'); git log --format=%s -3 | grep -q "refactor($last)" || { echo "last stage missing"; exit 1; }
git rev-parse HEAD^{tree} > ../tree.sha; git archive -o ../tree.tar HEAD
