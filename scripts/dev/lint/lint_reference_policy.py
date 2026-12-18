"""Check added text and paths against the repository reference policy."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from bisect import bisect_right
from pathlib import Path

POLICY_FILES = frozenset({"scripts/dev/lint/lint_reference_policy.py"})
PROHIBITED_NAMES = frozenset(
    {
        "arca",
        "arcas",
        "arclet",
        "arclets",
        "isaac",
        "dbcert",
        "dbcerts",
        "lakebox",
        "ucode",
        "dbexec",
        "spog",
    }
)
PHRASES = re.compile(
    r"databricks[\s_-]*(?:internal|corp(?:orate)?|employees?|network|only)"
    r"|(?:internal|corp(?:orate)?)[\s_-]*databricks"
    r"|databricks-eng(?:/|\b)"
    r"|\binternal[-_]beta\b"
    r"|\be2[-_]dogfood\b",
    re.IGNORECASE,
)
HOST_SUFFIXES = ("databricks.com", "databricksapps.com", "azuredatabricks.net")
PUBLIC_HOSTS = frozenset(
    {
        "www.databricks.com",
        "docs.databricks.com",
        "accounts.cloud.databricks.com",
        "login.databricks.com",
    }
)


def host_pattern(suffixes: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(suffix) for suffix in suffixes)
    return re.compile(
        r"(?<![\w.-])(?:[a-z0-9-]+\.)+(?:" + alternatives + r")(?![\w-]|\.[\w-])",
        re.IGNORECASE,
    )


HOST = host_pattern(HOST_SUFFIXES)


def _violation_lines(text: str) -> set[int]:
    """Return LF-based locations, including phrases that wrap across lines."""
    words = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", text)
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", words)
    lines = set()
    original_lines = text.split("\n")
    for line_number, normalized in enumerate(words.split("\n"), 1):
        if PROHIBITED_NAMES.intersection(re.findall(r"[a-z]+", normalized.lower())) or any(
            match.group().lower() not in PUBLIC_HOSTS
            for match in HOST.finditer(original_lines[line_number - 1])
        ):
            lines.add(line_number)
    line_starts = [0, *(match.end() for match in re.finditer("\n", words))]
    position = 0
    while match := PHRASES.search(words, position):
        first_line = bisect_right(line_starts, match.start())
        for offset, segment in enumerate(match.group().split("\n")):
            if segment.strip():
                lines.add(first_line + offset)
        position = match.start() + 1
    return lines


def _references(line: str) -> set[str]:
    """Return the names, hosts and phrases one line holds; a phrase that wraps is not seen."""
    words = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", line)
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", words)
    found = PROHIBITED_NAMES.intersection(re.findall(r"[a-z]+", words.lower()))
    found |= {
        match.group().lower()
        for match in HOST.finditer(line)
        if match.group().lower() not in PUBLIC_HOSTS
    }
    found |= {re.sub(r"[\s_-]+", " ", match.group().lower()) for match in PHRASES.finditer(words)}
    return found


def violates(text: str) -> bool:
    """Match names in prose, snake_case, camelCase, and filenames."""
    return bool(_violation_lines(text))


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True).stdout


def check(
    root: Path,
    base: str | None = None,
    head: str | None = None,
    *,
    remote: str | None = None,
) -> list[str]:
    """Check staged changes, or the branch diff from a merge base."""
    if head and not base:
        raise ValueError("--head requires --base")
    revisions = ["--cached"]
    if base:
        target = head or "HEAD"
        ancestor = git(root, "merge-base", base, target).decode().strip()
        if remote:
            try:
                upstream = git(
                    root,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"refs/remotes/{remote}/HEAD^{{commit}}",
                )
            except subprocess.CalledProcessError as error:
                if error.returncode != 1:
                    raise
            else:
                # Check the whole branch, excluding history already on the remote default.
                # The old push tip can retain prerequisite commits from before a rebase.
                ancestor = (
                    git(root, "merge-base", upstream.decode().strip(), target).decode().strip()
                )
        revisions = [ancestor, target]
    options = ["--no-ext-diff", "--no-textconv", "--no-color"]
    entries = iter(
        git(
            root,
            "diff",
            *options,
            "--find-renames",
            *revisions,
            "--raw",
            "--no-abbrev",
            "-z",
            "--diff-filter=AMRT",
            "--",
        ).split(b"\0")
    )
    gone = iter(
        git(
            root,
            "diff",
            *options,
            "--find-renames",
            *revisions,
            "--raw",
            "--no-abbrev",
            "-z",
            "--diff-filter=D",
            "--",
        ).split(b"\0")
    )
    deleted: dict[str, tuple[set[str], set[str]]] = {}
    for metadata in gone:
        if not metadata:
            break
        gone_mode, _, gone_object_id = metadata[1:].split()[:3]
        gone_path = os.fsdecode(next(gone))
        path_refs, text_refs = deleted.setdefault(os.path.basename(gone_path), (set(), set()))
        path_refs |= _references(gone_path)
        if gone_mode == b"160000":
            continue
        for gone_line in git(root, "cat-file", "blob", gone_object_id.decode()).split(b"\n"):
            text_refs |= _references(gone_line.decode("utf-8", errors="replace"))
    findings = []
    for metadata in entries:
        if not metadata:
            break
        old_mode, mode, old_object_id, object_id, status = metadata[1:].split()
        old_path = os.fsdecode(next(entries))
        renamed = status.startswith(b"R")
        path = os.fsdecode(next(entries)) if renamed else old_path
        if path in POLICY_FILES:
            continue
        earlier = deleted.get(os.path.basename(path)) if status == b"A" else None
        new_path = status == b"A" and not (earlier and _references(path) <= earlier[0])
        same_names = renamed and _references(path) <= _references(old_path)
        if (new_path or (renamed and not same_names)) and violates(path):
            findings.append(f"{path}:1: prohibited reference in new path")
        if mode == b"160000":
            continue
        contents = git(root, "cat-file", "blob", object_id.decode())
        if b"\0" in contents[:8000]:
            continue
        violation_lines = _violation_lines(contents.decode("utf-8", errors="replace"))
        if not violation_lines:
            continue
        if status == b"A" or old_mode == b"160000" or old_path in POLICY_FILES:
            added_lines = violation_lines
            if earlier:
                lines = contents.decode("utf-8", errors="replace").split("\n")
                added_lines = {
                    number
                    for number in violation_lines
                    if not (found := _references(lines[number - 1])) or not found <= earlier[1]
                }
        else:
            patch = git(
                root,
                "diff",
                *options,
                "--text",
                "--unified=0",
                "--inter-hunk-context=0",
                old_object_id.decode(),
                object_id.decode(),
                "--",
            ).decode("utf-8", errors="replace")
            added_lines = set()
            removed: set[str] = set()
            line_number = None
            for line in patch.split("\n"):
                hunk = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
                if hunk:
                    line_number = int(hunk[1])
                    removed = set()
                elif line_number is not None and line.startswith("-"):
                    removed |= _references(line[1:])
                elif line_number is not None and line.startswith("+"):
                    # A line restating only what its hunk removed (a moved path) adds nothing.
                    found = _references(line[1:])
                    if not found or not found <= removed:
                        added_lines.add(line_number)
                    line_number += 1
                elif line_number is not None and line.startswith(" "):
                    line_number += 1
        findings.extend(
            f"{path}:{line_number}: prohibited reference in added text"
            for line_number in sorted(violation_lines & added_lines)
        )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("PRE_COMMIT_FROM_REF"))
    parser.add_argument("--head", default=os.environ.get("PRE_COMMIT_TO_REF"))
    parser.add_argument(
        "--pre-push",
        action="store_true",
        default="PRE_COMMIT_REMOTE_NAME" in os.environ,
        help="Require both push revisions.",
    )
    args = parser.parse_args()
    try:
        if args.pre_push and not (args.base and args.head):
            raise ValueError("--pre-push requires both --base and --head")
        findings = check(
            Path.cwd(),
            args.base,
            args.head,
            remote=os.environ.get("PRE_COMMIT_REMOTE_NAME", "origin") if args.pre_push else None,
        )
    except (subprocess.CalledProcessError, ValueError):
        print(
            "reference-policy: cannot determine changes; check the base/head revisions",
            file=sys.stderr,
        )
        return 2
    for finding in findings:
        print(finding)
    if findings:
        print("Use generic names and synthetic examples. Do not add inline suppressions.")
    return int(bool(findings))


if __name__ == "__main__":
    sys.exit(main())
