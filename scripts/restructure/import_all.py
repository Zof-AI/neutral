"""Import every ``zof_neutral`` module on its own, so a hidden import cycle can't pass unnoticed.

Compare two trees with ``--out``: a module that failed before the move is not the move's fault.
Uses fork, so run it on Linux or in a container.
"""

from __future__ import annotations

import argparse
import importlib
import os
import pkgutil
import sys
import traceback
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import zof_neutral


def modules() -> list[str]:
    found = [
        m.name
        for m in pkgutil.walk_packages(zof_neutral.__path__, "zof_neutral.", lambda _n: None)
    ]
    skip = ("zof_neutral.db.migrations.", "zof_neutral.__main__")
    return sorted(
        name for name in found if not name.startswith(skip) and not name.endswith(".__main__")
    )


def check(name: str) -> tuple[str, str]:
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read)
        sys.stdout = sys.stderr = open(os.devnull, "w")  # noqa: SIM115 — the child exits
        message = ""
        try:
            importlib.import_module(name)
        except BaseException:  # noqa: BLE001 — report any failure, including SystemExit
            message = traceback.format_exc(limit=-3)
        os.write(write, message.encode()[-4000:])
        os._exit(0)
    os.close(write)
    with os.fdopen(read, "rb") as stream:
        message = stream.read().decode(errors="replace")
    os.waitpid(pid, 0)
    return name, message


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="write the failing module names here")
    args = parser.parse_args()
    names = modules()
    with ProcessPoolExecutor(os.cpu_count()) as pool:
        failures = [(name, why) for name, why in pool.map(check, names, chunksize=8) if why]
    for name, why in failures:
        print(f"{name}: {why.strip().splitlines()[-1]}")
    print(f"{len(names)} modules, {len(failures)} failures")
    if args.out:
        args.out.write_text("".join(f"{name}\n" for name, _ in failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
