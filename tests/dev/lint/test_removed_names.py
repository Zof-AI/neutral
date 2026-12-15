"""Names of removed integrations must not come back anywhere in the tracked tree."""

import re
import subprocess
from pathlib import Path

import pytest

from dev.lint import lint_reference_policy as policy

_ROOT = Path(__file__).resolve().parents[3]
# Legal notices, release history and applied migrations are records: they keep their text.
_RECORDS = ("LICENSE", "NOTICE", "CHANGELOG.md", "zof_neutral/db/migrations/versions/")
# Parts of the tree still being cleaned.
_PENDING = (
    "web/",
    "feature-map/",
    "dev/lint/sleep_then_assert_baseline.json",
    "tests/browser_ui/",
    "tests/e2e_ui/",
    "tests/server/test_managed_hosts.py",
)


def _removed_names_in(text: str) -> bool:
    return any(map(policy.is_removed_name, set(re.findall(r"[a-z]+", text.lower()))))


def test_tracked_files_do_not_name_removed_integrations() -> None:
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=_ROOT, capture_output=True, text=True, check=False
    )
    if listed.returncode:
        pytest.skip("needs a git checkout")
    found = []
    for name in filter(None, listed.stdout.split("\0")):
        if name.startswith(_RECORDS + _PENDING):
            continue
        if _removed_names_in(policy.split_words(name)):
            found.append(f"{name} (file name)")
        path = _ROOT / name
        if path.is_symlink() or not path.is_file():
            continue
        contents = path.read_bytes()
        if b"\0" not in contents[:8000] and _removed_names_in(
            policy.split_words(contents.decode("utf-8", errors="replace"))
        ):
            found.append(name)
    assert found == []


def test_removed_names_are_matched_only_as_whole_words(monkeypatch: pytest.MonkeyPatch) -> None:
    digest = "12c95d6645a252075a5013da2a05c88574be0741164e794a875471362b088edc"  # "sampletool"
    monkeypatch.setattr(policy, "REMOVED_NAME_DIGESTS", frozenset({digest}))
    policy.is_removed_name.cache_clear()
    try:
        assert policy.violates("useSampletoolHost")
        assert policy.violates("SAMPLETOOL_HOST")
        assert not policy.violates("sampletoolbox")
    finally:
        policy.is_removed_name.cache_clear()
