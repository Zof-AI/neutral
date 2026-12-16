# Install today's release the documented way, use it, then upgrade to the new layout with its own command.
set -uo pipefail
export HOME=/tmp/home UV_LINK_MODE=copy; mkdir -p $HOME; export PATH="$HOME/.local/bin:$PATH"; unset ZOF_NEUTRAL_SKIP_WEB_UI
R=/tmp/r.git; U=https://github.com/Zof-AI/zof-neutral.git; step(){ echo "INSTALL $*"; }
git config --global user.name t; git config --global user.email t@example.invalid; git config --global protocol.file.allow always
git init -q --bare -b main $R; git init -q -b main /tmp/w; cd /tmp/w; git remote add o $R
git fetch -q --depth 1 $U "$RELEASE"; git checkout -q FETCH_HEAD; rm -rf .git; git init -q -b main .; git remote add o $R; git add -A -f; git commit -qm release; git push -q o main
git config --global url."file://$R".insteadOf $U
step "old install"; cp scripts/install_oss.sh /tmp/old_install.sh; bash /tmp/old_install.sh --help 2>&1 | head -25
uv tool install -q --python 3.12 "git+$U" 2>&1 | tail -5; zof-neutral --version; step "old install exit=$?"
zof-neutral server --background 2>&1 | tail -4; sleep 8; P=$(grep -rhoE '"port": *[0-9]+' $HOME/.zof-neutral 2>/dev/null | grep -oE '[0-9]+' | head -1); curl -s -o /dev/null -w "INSTALL old server http=%{http_code}\n" http://127.0.0.1:${P:-6767}/health; ls $HOME/.zof-neutral | head -20
zof-neutral config set --global model=upgrade-check-model 2>&1 | tail -1
zof-neutral session create --agent claude --title upgrade-check-chat 2>&1 | tail -3
step "before upgrade $(python3 $GITHUB_WORKSPACE/ci/chats.py $HOME/.zof-neutral)"; zof-neutral stop 2>&1 | tail -1
git rm -rqf . ; git clean -fdxq; tar xf "$GITHUB_WORKSPACE/tree/tree.tar"; git add -A -f; git commit -qm "new layout"; git push -q o main
step "upgrade"; zof-neutral upgrade --check 2>&1 | tail -5; timeout 900 zof-neutral upgrade --force 2>&1 | tail -25; step "upgrade exit=${PIPESTATUS[0]}"
zof-neutral --version; step "new version exit=$?"; ls $(uv tool dir)/zof-neutral/lib/python3*/site-packages/zof_neutral | tr '\n' ' '
zof-neutral server --background 2>&1 | tail -4; sleep 8; P=$(grep -rhoE '"port": *[0-9]+' $HOME/.zof-neutral 2>/dev/null | grep -oE '[0-9]+' | head -1); curl -s -o /tmp/i.html -w "INSTALL new server http=%{http_code}\n" http://127.0.0.1:${P:-6767}/; grep -c '<div id="root"' /tmp/i.html
step "after upgrade $(python3 $GITHUB_WORKSPACE/ci/chats.py $HOME/.zof-neutral)"
step "setting kept: $(zof-neutral config list 2>&1 | grep -c upgrade-check-model)"
zof-neutral upgrade --dry-run 2>&1 | tail -6; zof-neutral stop 2>&1 | tail -2
step "fresh install with the new script"; uv tool uninstall zof-neutral 2>&1 | tail -1; bash scripts/install_oss.sh --help 2>&1 | head -4; uv tool install -q --python 3.12 "git+$U" 2>&1 | tail -5; zof-neutral --version; step "fresh exit=$?"
step "existing clone"; git clone -q $R /tmp/c; cd /tmp/c; git checkout -q HEAD~1 -B main; export ZOF_NEUTRAL_SKIP_WEB_UI=true; uv sync -q --extra all --group dev; .venv/bin/zof-neutral --version; step "clone before exit=$?"
git pull -q --ff-only; .venv/bin/zof-neutral --version 2>&1 | tail -1; step "clone after pull, before sync"
uv sync -q --extra all --group dev; .venv/bin/zof-neutral --version; step "clone after sync exit=$?"; .venv/bin/zof-neutral upgrade --dry-run 2>&1 | tail -6; git status --short | head -5
