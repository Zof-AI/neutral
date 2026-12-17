"""Locate a source checkout by its marker files, so paths survive layout changes."""

from __future__ import annotations

from pathlib import Path

import zof_neutral

_MARKERS = (".git", "NOTICE", "pnpm-workspace.yaml")

# Each named part lists its new-layout path first, then the old one.
_PARTS: dict[str, tuple[str, ...]] = {
    "web": ("apps/web", "web"),
    "sdk-python": ("packages/sdk-python", "sdks/python-client"),
    "sdk-ui": ("packages/sdk-ui", "sdks/ui"),
    "scripts": ("scripts",),
}

# Where the zof_neutral package sits inside a checkout, new layout first.
PACKAGE_DIRS = ("packages/neutral/src/zof_neutral", "zof_neutral")


def find_checkout_root(start: Path | None = None, *, needs_git: bool = True) -> Path | None:
    """Return the nearest directory at or above *start* holding every checkout marker.

    Pass ``needs_git=False`` to accept an unpacked source archive, which has no ``.git``.
    """
    markers = _MARKERS if needs_git else tuple(m for m in _MARKERS if m != ".git")
    here = (start if start is not None else Path(__file__)).resolve()
    for candidate in (here, *here.parents):
        if all((candidate / marker).exists() for marker in markers):
            return candidate
    return None


def source_checkout_root(
    package_dir: Path | None = None, *, needs_git: bool = True
) -> Path | None:
    """Return the checkout this package runs from, or ``None`` for an installed wheel.

    The package must sit at a known place in the checkout: a wheel in a venv inside some
    other repo that happens to carry the markers is not a source checkout.
    """
    default = Path(zof_neutral.__file__).parent
    package = (package_dir if package_dir is not None else default).resolve()
    root = find_checkout_root(package, needs_git=needs_git)
    if root is None or package not in {root / rel for rel in PACKAGE_DIRS}:
        return None
    return root


def checkout_path(*names: str, root: Path | None = None) -> Path | None:
    """Return the named checkout part (plus any sub-path) in whichever layout exists."""
    name, *rest = names
    candidates = _PARTS[name]
    base = root if root is not None else source_checkout_root()
    if base is None:
        return None
    for rel in candidates:
        if (base / rel).exists():
            return base.joinpath(rel, *rest)
    return None
