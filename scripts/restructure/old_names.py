"""Rename code identifiers, modules and files that still carry the forked project's names.

Run from the checkout root: `python3 scripts/restructure/old_names.py report|apply`.
The rules live in `old_names.toml`, so the same rename replays on any commit.
`apply` stages its changes.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
import tomllib
from pathlib import Path

RULES = Path(__file__).with_name("old_names.toml")
CANDIDATE = re.compile(r"(?i:arca|isaac|omni)")
WORD = re.compile(r"[A-Za-z0-9_\-]")
# The old part counts only as a whole word part: `arcaPath`, `ArcaHost`, `ARCA_X`, `arca-connect`.
SWAPS = [
    (
        re.compile(
            r"(?:(?<=^)|(?<=[_\-]))arca(?=[A-Z_\-0-9]|$)|(?<=[a-z0-9])Arca(?![a-z])|^Arca(?![a-z])"
        ),
        "Devbox",
    ),
    (re.compile(r"(?:(?<=^)|(?<=[_\-]))ARCA(?=[_\-]|$)"), "DEVBOX"),
    (
        re.compile(
            r"(?:(?<=^)|(?<=[_\-]))isaac(?=[A-Z_\-0-9]|$)|(?<=[a-z0-9])Isaac(?![a-z])|^Isaac(?![a-z])"
        ),
        "Wrapper",
    ),
    (re.compile(r"(?:(?<=^)|(?<=[_\-]))ISAAC(?=[_\-]|$)"), "WRAPPER"),
]
# Bare module names, renamed only where they name our own desktop modules.
MODULES = {"arca": "devbox", "isaac": "wrapper"}
MODULE_FILES = ("apps/desktop/**",)


def swap(token: str) -> str:
    out = token
    for pattern, new in SWAPS:

        def repl(m: re.Match[str], new: str = new) -> str:
            word = m.group(0)
            if word.islower():
                return new.lower()
            return (
                new
                if word[0].isupper() and not word.isupper()
                else new.upper()
                if word.isupper()
                else new
            )

        out = pattern.sub(repl, out)
    return out


def tracked(root: Path, grep: bool = False) -> list[str]:
    cmd = (
        [
            "git",
            "grep",
            "-z",
            "-l",
            "-i",
            "-I",
            "-E",
            "arca|isaac|omni|zof-ai\\\\?/zof-neutral",
        ]
        if grep
        else ["git", "ls-files", "-z"]
    )
    out = subprocess.run(cmd, cwd=root, capture_output=True, check=False).stdout
    return [p for p in out.decode().split("\0") if p]


def tokens(text: str) -> set[str]:
    found = set()
    for m in CANDIDATE.finditer(text):
        a, b = m.start(), m.end()
        while a > 0 and WORD.match(text[a - 1]):
            a -= 1
        while b < len(text) and WORD.match(text[b]):
            b += 1
        found.add(text[a:b])
    return found


def skipped(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, g) for g in globs)


def read_text(root: Path, path: str) -> str | None:
    p = root / path
    if p.is_symlink() or not p.is_file():
        return None
    try:
        return p.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def plan(root: Path, rules: dict) -> tuple[dict[str, str], dict[str, set[str]], list[str]]:
    keep = set(rules["keep"]) | set(rules["bare"])
    kebab = set(rules["kebab"])
    overrides: dict[str, str] = rules.get("rename", {})
    renames: dict[str, str] = {}
    left: dict[str, set[str]] = {}
    files = [p for p in tracked(root, grep=True) if not skipped(p, rules["skip"])]
    for path in files:
        text = read_text(root, path)
        if text is None:
            continue
        for token in tokens(text):
            new = overrides.get(token) or swap(token)
            if token in keep or new == token:
                if token not in keep and token not in overrides:
                    left.setdefault(token, set()).add(path)
                continue
            if "-" in token and token not in kebab:
                left.setdefault(token, set()).add(path)
                continue
            renames[token] = new
    return renames, left, files


def module_pattern() -> re.Pattern[str]:
    names = "|".join(MODULES)
    # `require("./arca")`, `path.join(src, "arca")`, `const arca = ...`, `arca.run(...)`, also
    # wrapped before the dot, and `arca\\.run` in a test's source regex; never `arca.ssh`.
    return re.compile(
        "|".join(
            [
                rf"(?<=[\"'`]\./)({names})(?=(?:\.js)?[\"'`])",
                rf"(?<=/src/)({names})(?=(?:\.js)?[\"'`])",
                rf"(?<=\(src, \")({names})(?=\")",
                rf"(?<=\bconst )({names})(?= = require)",
                rf"(?<![\w.\-/\"'`])({names})(?=\s*\??\.(?!ssh\b)[a-zA-Z_])",
                rf"(?<![\w.\-/\"'`\\])({names})(?=\\\.[a-zA-Z_])",
            ]
        )
    )


def rewrite(
    text: str,
    path: str,
    token_re: re.Pattern[str] | None,
    renames: dict[str, str],
    texts: list[dict],
) -> str:
    for rule in texts:
        if not skipped(path, rule.get("skip", [])):
            text = re.sub(rule["pattern"], rule["replace"], text)
    if token_re is not None:
        text = token_re.sub(lambda m: renames[m.group(0)], text)
    if any(fnmatch.fnmatch(path, g) for g in MODULE_FILES):
        text = module_pattern().sub(lambda m: MODULES[m.group(0)], text)
    return text


def new_path(path: str, renames: dict[str, str]) -> str:
    parts = path.split("/")
    out = []
    for part in parts:
        stem, dot, ext = part.partition(".")
        if stem in renames:
            stem = renames[stem]
        elif "-" not in stem and swap(stem) != stem:
            stem = swap(stem)
        elif stem in MODULES and any(fnmatch.fnmatch(path, g) for g in MODULE_FILES):
            stem = MODULES[stem]
        out.append(stem + dot + ext)
    return "/".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["report", "apply"])
    args = ap.parse_args()
    root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    rules = tomllib.loads(RULES.read_text(encoding="utf-8"))
    renames, left, files = plan(root, rules)
    if args.command == "report":
        for old, new in sorted(renames.items()):
            print(f"RENAME {old} -> {new}")
        for token, paths in sorted(left.items()):
            print(f"LEFT {token}  ({len(paths)} files, e.g. {sorted(paths)[0]})")
        return 0
    reviewed = set(rules.get("reviewed", []))
    if set(renames) != reviewed:
        print(
            "names not in the reviewed list; review them, then update `reviewed`:",
            file=sys.stderr,
        )
        for token in sorted(set(renames) ^ reviewed):
            print(f"  {token} -> {renames.get(token, '(gone)')}", file=sys.stderr)
        return 1
    token_re = (
        re.compile(
            r"(?<![A-Za-z0-9_\-])("
            + "|".join(map(re.escape, sorted(renames, key=len, reverse=True)))
            + r")(?![A-Za-z0-9_\-])"
        )
        if renames
        else None
    )
    changed = 0
    for path in files:
        text = read_text(root, path)
        if text is None:
            continue
        new = rewrite(text, path, token_re, renames, rules.get("text", []))
        if new != text:
            (root / path).write_text(new, encoding="utf-8")
            changed += 1
    every = [p for p in tracked(root) if not skipped(p, rules["skip"])]
    moves = [(p, new_path(p, renames)) for p in every if new_path(p, renames) != p]
    for old, new in moves:
        (root / new).parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "mv", old, new], cwd=root, check=True)
    subprocess.run(["git", "add", "-u"], cwd=root, check=True)
    print(f"old names: {len(renames)} renamed, {changed} files edited, {len(moves)} files moved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
