# Fast checks on both trees: imports one by one, help, start-up time, lint, types, old paths.
a(){ (cd "$GITHUB_WORKSPACE/$1" && shift && "$@"); }
for s in before after; do
  cd "$GITHUB_WORKSPACE/$s"; export PATH="$PWD/.venv/bin:$PATH0"
  I=/tmp/import_all.py; python $I --out /tmp/$s.i | tail -25 | sed "s/^/IMPORTS $s /"
  for m in zof_neutral.cli zof_neutral.cli.app zof_neutral.harnesses.claude_native.message_display_hook zof_neutral.harnesses.claude_native.hook zof_neutral.runner.identity zof_neutral.server.app; do
    for n in 1 2 3 4 5; do python -X importtime -c "import $m" 2>&1 | tail -1 | awk -F'|' '{print $2+0}'; done | sort -n | sed -n 3p | sed "s/^/TIME $s $m us=/"; done
  python -c '
import click
from zof_neutral.cli import cli
def walk(c,n,p=None):
    ctx=click.Context(c,info_name=n,parent=p,terminal_width=100); print("=====",ctx.command_path); print(c.get_help(ctx))
    for x in (sorted(c.list_commands(ctx)) if isinstance(c,click.Group) else []):
        k=c.get_command(ctx,x); k and walk(k,x,ctx)
walk(cli,"zof-neutral")' > /tmp/$s.help 2>/tmp/$s.err || tail -3 /tmp/$s.err
  python -P -m zof_neutral.cli --help > /tmp/$s.m1 2>&1; python -P -m zof_neutral --help > /tmp/$s.m2 2>&1; zof-neutral --help > /tmp/$s.m3 2>&1
  echo "HELP $s $(grep -c ===== /tmp/$s.help) commands; $(head -1 /tmp/$s.m1)"
  ruff check . 2>&1 | tail -1 | sed "s/^/RUFF $s /"; ruff format --check . 2>&1 | tail -1 | sed "s/^/FORMAT $s /"
  pyrefly check --output-format min-text > /tmp/$s.ty 2>&1; tail -1 /tmp/$s.ty | sed "s/^/TYPES $s /"; grep -E '^ *ERROR' /tmp/$s.ty | head -40 | cut -c1-260 | sed "s/^/TY-$s /"
done
for x in help m1 m2 m3; do cmp /tmp/before.$x /tmp/after.$x && echo "SAME $x"; done; diff /tmp/before.help /tmp/after.help | head -20
cd "$GITHUB_WORKSPACE/after"
ruff check . --output-format concise 2>&1 | head -40 | sed 's/^/R /'
python3 scripts/restructure/group.py --residue | tail -40 | sed 's/^/RESIDUE /'
python3 "$GITHUB_WORKSPACE/ci/tokens.py" | tail -80
python scripts/dev/lint/lint_plane_imports.py 2>&1 | tail -5 | sed 's/^/PLANES /'
python -m pytest -q -n 4 -p no:cacheprovider --timeout=200 packages/neutral/tests/restructure packages/neutral/tests/scripts/test_restructure_*.py 2>&1 | grep -E '^(E  |FAILED|ERROR|[0-9]+ )' | cut -c1-260 | head -50 | sed 's/^/OLDPATHS /'
cd "$GITHUB_WORKSPACE/after"; export PATH="$PWD/.venv/bin:$PATH0"
echo "OLDADDR git $(git ls-remote https://github.com/Zof-AI/zof-neutral.git HEAD | cut -c1-12)"
echo "OLDADDR api $(curl -s -o /dev/null -L -w '%{http_code} %{url_effective}' https://api.github.com/repos/Zof-AI/zof-neutral)"
python -c "from zof_neutral.update_check import _latest_nightly_version as v; print('OLDADDR nightly', v('https://github.com/Zof-AI/zof-neutral'), v('https://github.com/Zof-AI/neutral'))"
