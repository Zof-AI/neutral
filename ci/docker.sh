# Build the server image the way deploy/README.md does, then start its CLI.
set -uo pipefail
cd work
docker build -q -f deploy/docker/Dockerfile -t neutral-check . > /tmp/id 2>/tmp/err; c=$?; tail -30 /tmp/err | cut -c1-300; echo "GATE docker-build exit=$c"
[ $c = 0 ] || exit 1
docker run --rm --entrypoint zof-neutral neutral-check --version; echo "GATE docker-cli exit=$?"
docker run --rm --entrypoint python neutral-check -c "import zof_neutral.server.app, zof_neutral.cli; print('imports ok')"; echo "GATE docker-imports exit=$?"
docker run --rm --entrypoint sh neutral-check -c 'test -f "$(python -c "import zof_neutral,os;print(os.path.dirname(zof_neutral.__file__))")/server/static/web-ui/index.html"'; echo "GATE docker-webui exit=$?"
