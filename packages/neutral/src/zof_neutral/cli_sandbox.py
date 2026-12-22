"""Sandbox CLI commands: check a machine can run server-managed sandboxes."""

from __future__ import annotations

from typing import Any

import click

_DEFAULT_SERVER_URL = "http://zof-neutral:8000"


def _configured_docker_entry() -> dict[str, Any] | None:
    """The server config's Docker provider entry, or ``None`` when it sets none."""
    from zof_neutral.server.managed_hosts import parse_sandbox_config
    from zof_neutral.server.server_config import load_server_config

    raw = load_server_config(strict=True).get("sandbox")
    deployment = parse_sandbox_config(raw)
    if deployment is None or deployment.for_provider("docker") is None:
        return None
    [entry] = [e for e in raw.get("providers", [raw]) if e.get("provider") == "docker"]
    return {"server_url": raw.get("server_url"), **entry}


@click.group("sandbox")
def sandbox() -> None:
    """
    Check sandbox providers for server-managed sessions.

    \b
    Subcommands:
      docker-check  Check this machine can run Docker sandboxes.
    """


@sandbox.command("docker-check")
@click.option(
    "--server-container",
    default=None,
    help="Server container name; detected automatically when the CLI runs inside it.",
)
@click.option(
    "--network",
    type=click.Choice(["none", "egress"]),
    default=None,
    help="Network mode to check; default: the server's sandbox.docker.network, or none.",
)
@click.option(
    "--docker-host",
    default=None,
    help="Engine API endpoint (unix:///… or tcp://…); default: the server's, DOCKER_HOST or "
    "the local socket.",
)
@click.option(
    "--allow-insecure-tcp",
    is_flag=True,
    help="Allow a tcp:// Docker host without TLS, as sandbox.docker.allow_insecure_tcp does.",
)
@click.option(
    "--allow-shared-kernel",
    is_flag=True,
    help="Accept plain rootful Docker, as sandbox.docker.allow_shared_kernel does.",
)
@click.option(
    "--server-url",
    default=None,
    help="The sandbox.server_url sandboxes dial back to; default: the server's, or "
    f"{_DEFAULT_SERVER_URL}.",
)
@click.option(
    "--probe/--no-probe",
    default=True,
    show_default=True,
    help="Start a throwaway sandbox and check from inside what it can reach.",
)
def sandbox_docker_check(
    server_container: str | None,
    network: str | None,
    docker_host: str | None,
    allow_insecure_tcp: bool,
    allow_shared_kernel: bool,
    server_url: str | None,
    probe: bool,
) -> None:
    """
    Check that this machine can run server-managed sessions in Docker sandboxes.

    Uses the server config's sandbox settings when there are any; options override them.
    """
    from zof_neutral.server.managed_hosts import docker_launcher_factory
    from zof_neutral.server.server_config import ServerConfigError

    flags = {
        "server_container": server_container,
        "network": network,
        "docker_host": docker_host,
        "allow_insecure_tcp": allow_insecure_tcp or None,
        "allow_shared_kernel": allow_shared_kernel or None,
    }
    try:
        entry = _configured_docker_entry()
        settings = {
            **((entry or {}).get("docker") or {}),
            **{key: value for key, value in flags.items() if value is not None},
        }
        if network == "none":
            # The allow list is only valid with egress, which this flag turns off.
            settings.pop("egress_allow_hosts", None)
        launcher = docker_launcher_factory({"docker": settings})()
    except (ServerConfigError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None
    server_url = server_url or (entry or {}).get("server_url") or _DEFAULT_SERVER_URL
    results = launcher.diagnose(server_url=server_url, probe=probe)
    for ok, message in results:
        click.echo(f"{'✓' if ok else '✗'} {message}")
    if not all(ok for ok, _ in results):
        raise SystemExit(1)
    if entry is not None:
        click.echo("\nReady, with the server's sandbox settings.")
        return
    click.echo(
        "\nReady. Add this to the server config (see deploy/docker/README.md):\n\n"
        "  sandbox:\n"
        "    provider: docker\n"
        f"    server_url: {server_url}\n"
        f"    docker:\n      network: {network or 'none'}\n"
        + ("      allow_shared_kernel: true\n" if allow_shared_kernel else "")
    )
