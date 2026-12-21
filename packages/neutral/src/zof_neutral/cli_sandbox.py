"""Sandbox CLI commands: check a machine can run server-managed sandboxes."""

from __future__ import annotations

import click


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
    default="none",
    show_default=True,
    help="Network mode to check, as set in sandbox.docker.network.",
)
@click.option(
    "--docker-host",
    default=None,
    help="Engine API endpoint (unix:///… or tcp://…); default: DOCKER_HOST or the local socket.",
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
    default="http://zof-neutral:8000",
    show_default=True,
    help="The sandbox.server_url sandboxes dial back to.",
)
@click.option(
    "--probe/--no-probe",
    default=True,
    show_default=True,
    help="Start a throwaway sandbox and check from inside what it can reach.",
)
def sandbox_docker_check(
    server_container: str | None,
    network: str,
    docker_host: str | None,
    allow_insecure_tcp: bool,
    allow_shared_kernel: bool,
    server_url: str,
    probe: bool,
) -> None:
    """Check that this machine can run server-managed sessions in Docker sandboxes."""
    from zof_neutral.onboarding.sandboxes.docker import DockerSandboxLauncher

    launcher = DockerSandboxLauncher(
        server_container=server_container,
        network=network,
        docker_host=docker_host,
        allow_insecure_tcp=allow_insecure_tcp,
        allow_shared_kernel=allow_shared_kernel or None,
    )
    results = launcher.diagnose(server_url=server_url, probe=probe)
    for ok, message in results:
        click.echo(f"{'✓' if ok else '✗'} {message}")
    if not all(ok for ok, _ in results):
        raise SystemExit(1)
    click.echo(
        "\nReady. Add this to the server config (see deploy/docker/README.md):\n\n"
        "  sandbox:\n"
        "    provider: docker\n"
        f"    server_url: {server_url}\n"
        f"    docker:\n      network: {network}\n"
        + ("      allow_shared_kernel: true\n" if allow_shared_kernel else "")
    )
