# web.sh <shard> <shards>: the web app's type check (shard 1) and its tests, in either layout.
set -uo pipefail
cd work; D=web; [ -d apps/web ] && D=apps/web
pnpm install --frozen-lockfile --filter web > /tmp/install.log 2>&1 || { tail -20 /tmp/install.log; exit 1; }
if [ "$1" = 1 ]; then pnpm --filter web run type-check 2>&1 | tail -20; echo "GATE types exit=${PIPESTATUS[0]}"; fi
cd $D; pnpm exec vitest run --shard="$1/$2" --reporter=dot --reporter=junit --outputFile.junit="$GITHUB_WORKSPACE/junit.xml" > /tmp/vt.log 2>&1; s=$?
grep -E "Test Files|Tests  |FAIL " /tmp/vt.log | head -40 | cut -c1-300; echo "GATE web exit=$s"; exit 0
