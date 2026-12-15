# suite.sh <shard> <shards>: the unit suite, split the same way in either layout.
cd work; export PATH=$PWD/.venv/bin:$PATH
P=; [ -d packages/neutral/tests ] && P=packages/neutral/
git ls-files "${P}tests/" | grep -E '/test_[^/]*\.py$' | sed "s#^$P##" | sort | grep -vE '^tests/(e2e|e2e_ui|browser_ui|e2e_live|integration|restructure)/|test_claude_os_callback_isolation' | awk -v i="$1" -v n="$2" 'NR%n==i%n' | sed "s#^#$P#" > /tmp/files
if [ -n "$TESTS" ]; then for n in 1 2 3; do python -m pytest -q --timeout=180 -p no:cacheprovider -rfE --junitxml=/tmp/junit.xml $(for x in $TESTS; do echo "$P$x"; done) > /tmp/log 2>&1; echo "try $n exit=$?"; tail -25 /tmp/log | cut -c1-300; done; exit 0; fi
echo "FILES $(wc -l </tmp/files)"
timeout -s INT 5400 python -m pytest -q -n 4 --dist loadfile --timeout=180 --timeout-method=signal -m "not databricks and not nightly" -p no:cacheprovider -rfE --junitxml=/tmp/junit.xml $(cat /tmp/files) > /tmp/log 2>&1
echo "pytest exit=$?"; tail -60 /tmp/log | cut -c1-300
