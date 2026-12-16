# Replay the old-names rename on $BEFORE with the rules from $SOURCE; leaves tree.tar for the other jobs.
set -euo pipefail
cd work; url="https://github.com/$GITHUB_REPOSITORY.git"; git fetch -q --depth 2 "$url" "$SOURCE"; S=$(git rev-parse FETCH_HEAD)
V=$(grep -oE '"?prettier"?: *"[^"]+"' apps/web/package.json | grep -oE '[0-9][0-9.]+'); npm install --silent --prefix /tmp/pt "prettier@$V"
cp -R .venv /tmp/venv-bin-src; ln -s /tmp/venv-bin-src/bin /tmp/vb
export VENV_BIN=/tmp/vb PRETTIER=/tmp/pt/node_modules/.bin/prettier
git checkout -q "$S" -- scripts/restructure/old_names.py scripts/restructure/old_names.toml scripts/restructure/old_names.sh
git commit -q --no-verify -m "chore(restructure): add the old-names rename rules"
bash scripts/restructure/old_names.sh
git cherry-pick --no-verify "$S" >/dev/null 2>&1 || git -c core.hooksPath=/dev/null cherry-pick "$S"
git log --format='REPLAY %h %s' -3
python3 scripts/restructure/old_names.py report | sed 's/^/NAMES /' | grep -v '^NAMES RENAME' | head -60
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "replay stopped half way"; exit 1; }
git rev-parse HEAD^{tree} > ../tree.sha; git archive -o ../tree.tar HEAD
