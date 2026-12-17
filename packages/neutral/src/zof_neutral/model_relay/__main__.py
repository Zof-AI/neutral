"""``python -m zof_neutral.model_relay --config <path>``: run the relay outside the sandbox."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from zof_neutral.model_relay.server import run_relay_from_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m zof_neutral.model_relay",
        description="Serve the local model relay on the unix sockets named in its config.",
    )
    parser.add_argument("--config", required=True, type=Path, help="Path to relay.yaml.")
    args = parser.parse_args(argv)
    return run_relay_from_path(args.config)


if __name__ == "__main__":
    raise SystemExit(main())
