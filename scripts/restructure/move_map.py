#!/usr/bin/env python3
"""Move map for the apps/ + packages/ layout, and the checks that keep the move reproducible.

The move is replayed by script on any dev commit, so every command reads the tree it is given and
holds no state beyond rules.toml, refs.toml, stored_labels.txt and file_arith.txt.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tokenize
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
PROBE = "__move_map_probe__"
SYMLINK_MODE = "120000"
CODEMOD_SUFFIXES = (".py", ".pyi", ".md", ".toml", ".yaml", ".yml")
ROOT_CODEMOD_SUFFIXES = (".py", ".sh", ".toml", ".yaml", ".yml")
RELPATH_SUFFIXES = (
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".mts",
    ".cts",
    ".json",
    ".rb",
    ".sh",
    ".bash",
    ".yaml",
    ".yml",
    ".gradle",
    ".kts",
    ".swift",
    ".pbxproj",
    ".toml",
    ".html",
)
RELPATH_NAMES = ("Fastfile", "Podfile", "Gemfile", "Dockerfile", "justfile")
IMPORT_EXTS = (
    "",
    ".ts",
    ".tsx",
    ".js",
    ".mjs",
    ".cjs",
    ".json",
    "/index.ts",
    "/index.tsx",
    "/index.js",
)
SELF_EXCLUDE = ("scripts/restructure/", "tests/scripts/test_restructure_")


def fail(msg: str) -> int:
    print(msg, file=sys.stderr)
    return 1


# --- rules -------------------------------------------------------------------------------------


def glob_regex(pattern: str) -> re.Pattern[str]:
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("/**", i) and i + 3 == len(pattern):
            out.append("(?:/.*)?")
            i += 3
        elif pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


@dataclass
class Rule:
    index: int
    source: str
    dest: str | None
    regex: re.Pattern[str] = field(repr=False)

    @property
    def is_dir(self) -> bool:
        return self.source.endswith("/**")

    @property
    def src_dir(self) -> str:
        return self.source[:-3]

    @property
    def dest_dir(self) -> str:
        assert self.dest is not None
        return self.dest[:-3]

    def target(self, path: str) -> str:
        if self.dest is None:
            return path
        if self.is_dir:
            return self.dest_dir + path[len(self.src_dir) :]
        return self.dest


def load_rules(path: Path) -> list[Rule]:
    data = tomllib.loads(path.read_text())
    rules = []
    for i, raw in enumerate(data.get("rule", [])):
        src = raw["from"]
        dest = None if raw.get("keep") else raw["to"]
        if dest is not None and src.endswith("/**") != dest.endswith("/**"):
            raise SystemExit(f"rule {src!r}: a directory rule must map to a directory (/**)")
        rules.append(Rule(i, src, dest, glob_regex(src)))
    return rules


def match_rule(rules: list[Rule], path: str) -> Rule | None:
    for rule in rules:
        if rule.regex.match(path):
            return rule
    return None


def map_path(rules: list[Rule], path: str) -> str | None:
    rule = match_rule(rules, path)
    return None if rule is None else rule.target(path)


def map_dir(rules: list[Rule], path: str) -> str | None:
    mapped = map_path(rules, f"{path}/{PROBE}") if path not in ("", ".") else f"./{PROBE}"
    if mapped is None:
        return None
    return mapped[: -len(PROBE) - 1] or "."


# --- trees -------------------------------------------------------------------------------------


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


class Tree:
    """Tracked files of a commit (``ref``) or of the index plus working tree (``ref=None``)."""

    def __init__(self, repo: Path, ref: str | None, untracked: bool = True) -> None:
        self.repo = repo
        self.ref = ref
        self.files: dict[str, tuple[str, str]] = {}
        if ref is None:
            out = git(repo, "ls-files", "-s", "-z")
            for entry in out.split("\0"):
                if entry:
                    meta, path = entry.split("\t", 1)
                    mode, sha, _stage = meta.split()
                    self.files[path] = (mode, sha)
            others = (
                git(repo, "ls-files", "--others", "--exclude-standard", "-z") if untracked else ""
            )
            for path in others.split("\0"):
                if path:
                    self.files[path] = ("120000" if (repo / path).is_symlink() else "100644", "")
            self.files = {p: v for p, v in self.files.items() if os.path.lexists(repo / p)}
        else:
            out = git(repo, "ls-tree", "-r", "-z", "--full-tree", ref)
            for entry in out.split("\0"):
                if entry:
                    meta, path = entry.split("\t", 1)
                    mode, _type, sha = meta.split()
                    if mode != "160000":
                        self.files[path] = (mode, sha)
        self.dirs = {"."}
        for path in self.files:
            parent = PurePosixPath(path).parent
            while str(parent) != ".":
                self.dirs.add(str(parent))
                parent = parent.parent
        self._batch: subprocess.Popen[bytes] | None = None

    def exists(self, path: str) -> bool:
        return path in self.files or path in self.dirs

    def is_symlink(self, path: str) -> bool:
        return self.files.get(path, ("",))[0] == SYMLINK_MODE

    def read(self, path: str) -> str | None:
        if self.ref is None:
            try:
                data = (self.repo / path).read_bytes()
            except OSError:
                return None
        else:
            if self._batch is None:
                self._batch = subprocess.Popen(
                    ["git", "-C", str(self.repo), "cat-file", "--batch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
            assert self._batch.stdin and self._batch.stdout
            self._batch.stdin.write(f"{self.files[path][1]}\n".encode())
            self._batch.stdin.flush()
            header = self._batch.stdout.readline().split()
            size = int(header[2])
            data = self._batch.stdout.read(size + 1)[:size]
        if len(data) > 2_000_000 or b"\0" in data[:8000]:
            return None
        return data.decode("utf-8", errors="replace")

    def link_target(self, path: str) -> str:
        if self.ref is None:
            return os.readlink(self.repo / path)
        text = self.read(path)
        assert text is not None
        return text


@dataclass
class Plan:
    moves: dict[str, str]
    unmapped: list[str]
    collisions: dict[str, list[str]]
    unused: list[str]
    links: dict[str, tuple[str, str]]  # old path -> (old target, new target)
    rule_of: dict[str, Rule]


def build_plan(rules: list[Rule], tree: Tree) -> Plan:
    moves: dict[str, str] = {}
    rule_of: dict[str, Rule] = {}
    unmapped = []
    used: set[int] = set()
    for path in sorted(tree.files):
        rule = match_rule(rules, path)
        if rule is None:
            unmapped.append(path)
            continue
        used.add(rule.index)
        moves[path] = rule.target(path)
        rule_of[path] = rule
    by_dest: dict[str, list[str]] = {}
    for old, new in moves.items():
        by_dest.setdefault(new, []).append(old)
    collisions = {dest: olds for dest, olds in by_dest.items() if len(olds) > 1}
    unused = [r.source for r in rules if r.index not in used]
    links = {}
    for path in moves:
        if tree.is_symlink(path):
            target = tree.link_target(path)
            resolved = os.path.normpath(os.path.join(os.path.dirname(path), target))
            if resolved.startswith(".."):
                links[path] = (target, target)
                continue
            mapped = moves.get(resolved) or map_dir(rules, resolved) or resolved
            new_target = os.path.relpath(mapped, os.path.dirname(moves[path]) or ".")
            links[path] = (target, new_target)
    return Plan(moves, unmapped, collisions, unused, links, rule_of)


# --- commands: check / plan / map-path / apply / drift -------------------------------------------


def report_problems(plan: Plan) -> int:
    for path in plan.unmapped:
        print(f"unmapped: {path}")
    for dest, olds in sorted(plan.collisions.items()):
        print(f"collision: {dest} <- {', '.join(olds)}")
    for source in plan.unused:
        print(f"unused rule: {source}")
    return 1 if plan.unmapped or plan.collisions or plan.unused else 0


def cmd_check(args: argparse.Namespace, rules: list[Rule]) -> int:
    plan = build_plan(rules, Tree(args.repo, args.tree))
    status = report_problems(plan)
    print(
        f"{len(plan.moves)} files mapped, {len(plan.unmapped)} unmapped, "
        f"{len(plan.collisions)} collisions"
    )
    return status


def cmd_plan(args: argparse.Namespace, rules: list[Rule]) -> int:
    plan = build_plan(rules, Tree(args.repo, args.tree))
    for old, new in plan.moves.items():
        if old in plan.links:
            print(f"{old}\t{new}\t-> {plan.links[old][1]}")
        else:
            print(f"{old}\t{new}")
    return report_problems(plan)


def cmd_map_path(args: argparse.Namespace, rules: list[Rule]) -> int:
    status = 0
    for path in args.paths:
        mapped = map_path(rules, path)
        if mapped is None:
            status = fail(f"unmapped: {path}")
        else:
            print(mapped)
    return status


def apply_operations(repo: Path, rules: list[Rule], plan: Plan) -> list[tuple[list[str], str]]:
    """The `git mv` calls, as (sources, destination): whole directories where possible."""
    ops: list[tuple[list[str], str]] = []
    pending = {p for p, n in plan.moves.items() if p != n}
    dir_dests: list[str] = []
    for rule in rules:
        if rule.dest is None:
            continue
        mine = sorted(p for p in pending if plan.rule_of[p] is rule)
        if not mine:
            continue
        under = {p for p in pending if rule.is_dir and p.startswith(rule.src_dir + "/")}
        if (
            rule.is_dir
            and under == set(mine)
            and not os.path.lexists(repo / rule.dest_dir)
            and not any(rule.dest_dir.startswith(d + "/") for d in dir_dests)
        ):
            ops.append(([rule.src_dir], rule.dest_dir))
            dir_dests.append(rule.dest_dir)
        else:
            by_dest: dict[str, list[str]] = {}
            for path in mine:
                new = plan.moves[path]
                if PurePosixPath(path).name == PurePosixPath(new).name:
                    by_dest.setdefault(str(PurePosixPath(new).parent) + "/", []).append(path)
                else:
                    by_dest.setdefault(new, []).append(path)
            for dest, paths in sorted(by_dest.items()):
                for start in range(0, len(paths), 500):
                    ops.append((paths[start : start + 500], dest))
        pending -= set(mine)
    return ops


def blocked_destinations(repo: Path, plan: Plan, ops: list[tuple[list[str], str]]) -> list[str]:
    """Destinations already on disk (for example ignored files), where a move would fail."""
    whole = [(sources[0], dest) for sources, dest in ops if sources[0] not in plan.moves]
    blocked = [dest for _src, dest in whole if os.path.lexists(repo / dest)]
    for old, new in plan.moves.items():
        if old == new or any(old.startswith(src + "/") for src, _dest in whole):
            continue
        if os.path.lexists(repo / new):
            blocked.append(new)
    return sorted(blocked)


def cmd_apply(args: argparse.Namespace, rules: list[Rule]) -> int:
    repo = args.repo
    if git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        return fail("working tree is dirty: commit or stash first")
    untracked = [
        p for p in git(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if p
    ]
    if untracked:
        listing = "\n".join(f"  {p}" for p in untracked[:50])
        return fail(f"untracked files would block the move; remove or commit them:\n{listing}")
    plan = build_plan(rules, Tree(repo, None, untracked=False))
    if plan.unmapped or plan.collisions:
        report_problems(plan)
        return fail("move map does not cover this tree; add rules first")
    ops = apply_operations(repo, rules, plan)
    blocked = blocked_destinations(repo, plan, ops)
    if blocked:
        listing = "\n".join(f"  {p}" for p in blocked[:50])
        return fail(
            f"destinations already exist on disk (ignored files?); nothing was moved:\n{listing}"
        )
    try:
        for sources, dest in ops:
            parent = repo / (dest if dest.endswith("/") else str(PurePosixPath(dest).parent))
            parent.mkdir(parents=True, exist_ok=True)
            git(repo, "mv", *sources, dest)
        moved = len([1 for o, n in plan.moves.items() if o != n])
        for old, (old_target, new_target) in sorted(plan.links.items()):
            if old_target != new_target:
                link = repo / plan.moves[old]
                link.unlink()
                os.symlink(new_target, link)
                git(repo, "add", plan.moves[old])
                print(f"retargeted {plan.moves[old]} -> {new_target}")
        print(f"moved {moved} files")
    except SystemExit as exc:
        # The tree was clean with no untracked files at the start, so a hard reset restores it.
        git(repo, "reset", "-q", "--hard", "HEAD")
        return fail(f"{exc}\nmove failed; the checkout was reset to HEAD")
    return 0


def changed_files(repo: Path, since: str, tree: str | None, diff_filter: str) -> list[str]:
    spec = [since, tree] if tree else [since]
    out = git(repo, "diff", "--name-only", f"--diff-filter={diff_filter}", "-z", *spec)
    return [p for p in out.split("\0") if p]


def cmd_drift(args: argparse.Namespace, rules: list[Rule]) -> int:
    tree = Tree(args.repo, args.tree)
    plan = build_plan(rules, tree)
    status = 0
    for path in plan.unmapped:
        print(f"unmapped: {path}")
        status = 1
    added = changed_files(args.repo, args.since, args.tree, "A")
    for path in added:
        if path in plan.moves:
            print(f"added: {path} -> {plan.moves[path]}")
    touched = set(changed_files(args.repo, args.since, args.tree, "AM"))
    refs = load_refs(args.refs)
    for finding in relpath_findings(rules, tree, plan, only=touched):
        if not finding.covered(refs, finding.file):
            print(f"uncovered relative path: {finding}")
            status = 1
    for problem in refs_problems(refs, tree, rules, only=touched):
        print(f"refs: {problem}")
        status = 1
    return status


# --- refs ---------------------------------------------------------------------------------------


@dataclass
class Refs:
    edits: list[dict[str, str]]
    rewrites: list[dict[str, object]]
    keeps: list[dict[str, str]]


def load_refs(path: Path) -> Refs:
    if not path.exists():
        return Refs([], [], [])
    data = tomllib.loads(path.read_text())
    return Refs(data.get("edit", []), data.get("rewrite", []), data.get("keep", []))


def rewrite_prefixes(rules: list[Rule]) -> list[tuple[str, Rule]]:
    pairs = [(r.src_dir if r.is_dir else r.source, r) for r in rules if r.dest is not None]
    return sorted(pairs, key=lambda pair: -len(pair[0]))


def path_rewriter(
    rules: list[Rule], leading_slash: bool
) -> tuple[re.Pattern[str], dict[str, Rule]]:
    prefixes = rewrite_prefixes(rules)
    alternation = "|".join(re.escape(p) for p, _ in prefixes)
    lead = r"(?<![\w.\-/*])\./|(?<![\w.\-/*$])/" if leading_slash else r"(?<![\w.\-/*])\./"
    pattern = re.compile(
        rf"(?:(?P<lead>{lead})|(?<![\w.\-/*$@)]))(?P<path>{alternation})(?P<tail>/|(?=[\s\"'`,)\]:;|]|$))"
    )
    return pattern, dict(prefixes)


def rewrite_paths(text: str, rules: list[Rule], leading_slash: bool = False) -> tuple[str, int]:
    pattern, by_prefix = path_rewriter(rules, leading_slash)
    count = 0

    def sub(m: re.Match[str]) -> str:
        nonlocal count
        lead, prefix, tail = m.group("lead") or "", m.group("path"), m.group("tail")
        if not tail and not lead and "/" not in prefix:
            return m.group(0)
        rule = by_prefix[prefix]
        new = rule.dest_dir if rule.is_dir else rule.dest
        assert new is not None
        count += 1
        return f"{lead}{new}{tail}"

    return pattern.sub(sub, text), count


def locate(repo: Path, rules: list[Rule], old: str) -> Path:
    path = repo / old
    if path.exists():
        return path
    mapped = map_path(rules, old)
    return repo / mapped if mapped else path


def expand(rules: list[Rule], tree: Tree, patterns: list[str]) -> list[str]:
    out: list[str] = []
    for pattern in patterns:
        regex = glob_regex(pattern)
        hits = [p for p in tree.files if regex.match(p) and not tree.is_symlink(p)]
        if not hits:
            regex = glob_regex(map_path(rules, pattern) or pattern)
            hits = [p for p in tree.files if regex.match(p) and not tree.is_symlink(p)]
        out.extend(sorted(hits) or [pattern])
    return out


def refs_problems(
    refs: Refs, tree: Tree, rules: list[Rule], only: set[str] | None = None
) -> list[str]:
    problems = []
    for edit in refs.edits:
        if only is not None and edit["file"] not in only:
            continue
        path = locate(tree.repo, rules, edit["file"]) if tree.ref is None else None
        rel = str(path.relative_to(tree.repo)) if path else edit["file"]
        text = tree.read(rel) if rel in tree.files else None
        if text is None:
            problems.append(f"{edit['file']}: file missing")
        elif edit["old"] not in text and edit["new"] not in text:
            problems.append(f"{edit['file']}: no match for {edit['old']!r}")
    for rewrite in refs.rewrites:
        excluded = set(expand(rules, tree, list(rewrite.get("exclude", []))))  # type: ignore[arg-type]
        # A named file must match on its own; a glob must match somewhere.
        for pattern in rewrite["files"]:  # type: ignore[attr-defined]
            hits = 0
            files = [
                f
                for f in expand(rules, tree, [pattern])
                if (only is None or f in only) and f not in excluded
            ]
            for rel in files:
                text = tree.read(rel) if rel in tree.files else None
                if text is None:
                    problems.append(f"{rel}: file missing")
                    continue
                _, count = rewrite_paths(text, rules, bool(rewrite.get("leading_slash")))
                hits += count or any(new_prefix(r) in text for r in rules if r.dest)
            if files and hits == 0:
                problems.append(f"{pattern}: rewrite matches nothing")
    return problems


def new_prefix(rule: Rule) -> str:
    assert rule.dest is not None
    return (rule.dest_dir if rule.is_dir else rule.dest) + "/"


def apply_edit(text: str, old: str, new: str) -> str:
    """Replace ``old``; where ``new`` contains it, skip edited text so a rerun changes nothing."""
    if old not in new:
        return text.replace(old, new)
    return new.join(part.replace(old, new) for part in text.split(new))


def cmd_refs(args: argparse.Namespace, rules: list[Rule]) -> int:
    refs = load_refs(args.refs)
    tree = Tree(args.repo, None)
    only = None
    if args.only_changed_files:
        only = set(changed_files(args.repo, args.only_changed_files, None, "AMR"))
    if args.check:
        problems = refs_problems(refs, tree, rules, only)
        for problem in problems:
            print(problem)
        print(f"{len(refs.edits)} edits, {len(refs.rewrites)} rewrites, {len(problems)} problems")
        return 1 if problems else 0
    status = 0
    for edit in refs.edits:
        path = locate(args.repo, rules, edit["file"])
        rel = str(path.relative_to(args.repo))
        if only is not None and rel not in only and edit["file"] not in only:
            continue
        text = path.read_text() if path.exists() else None
        if text is None or (edit["old"] not in text and edit["new"] not in text):
            print(f"{edit['file']}: no match for {edit['old']!r}")
            status = 1
            continue
        path.write_text(apply_edit(text, edit["old"], edit["new"]))
    for rewrite in refs.rewrites:
        excluded = set(expand(rules, tree, list(rewrite.get("exclude", []))))  # type: ignore[arg-type]
        for rel in expand(rules, tree, list(rewrite["files"])):  # type: ignore[arg-type]
            if (only is not None and rel not in only) or rel in excluded:
                continue
            path = args.repo / rel
            if not path.exists():
                print(f"{rel}: file missing")
                status = 1
                continue
            text, _count = rewrite_paths(
                path.read_text(), rules, bool(rewrite.get("leading_slash"))
            )
            path.write_text(text)
    return status


# --- relpaths -----------------------------------------------------------------------------------

LITERAL = re.compile(r"""(["'`])((?:\./)?(?:\.\./)+[^"'`\s]*|\.\.(?:/\.\.)*)\1""")
JOIN = re.compile(
    r"""(?:path\.(?:join|resolve)|File\.join|File\.expand_path)\(\s*(?:__dirname|__dir__|import\.meta\.dirname)\s*,\s*"""
    r"""(?P<segs>(?:(["'])[^"'\n]*\2\s*,\s*)*(["'])[^"'\n]*\3)"""
)
SEG = re.compile(r"""(["'])([^"'\n]*)\1""")
CWD_CALL = re.compile(
    r"""(?:readFileSync|existsSync|readdirSync|statSync|path\.resolve)\(\s*(?:process\.cwd\(\)\s*,\s*)?(["'])([\w@][\w.\-@]*/[^"'\s$]*)\1"""
)


@dataclass
class Finding:
    file: str
    line: int
    old: str
    new: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line} {self.old} -> {self.new}"

    def covered(self, refs: Refs, old_file: str) -> bool:
        for edit in refs.edits:
            if edit["file"] == old_file and self.old in edit["old"] and self.new in edit["new"]:
                return True
        for keep in refs.keeps:
            if keep["file"] == old_file and self.old in keep.get("text", ""):
                return True
        return False


def scannable(path: str) -> bool:
    name = PurePosixPath(path).name
    if name in ("pnpm-lock.yaml", "package-lock.json", "uv.lock") or path.startswith(SELF_EXCLUDE):
        return False
    return path.endswith(RELPATH_SUFFIXES) or name in RELPATH_NAMES or name.endswith("ignore")


def package_dir(tree: Tree, path: str) -> str | None:
    parent = PurePosixPath(path).parent
    while True:
        if f"{parent}/package.json" in tree.files or (
            str(parent) == "." and "package.json" in tree.files
        ):
            return str(parent)
        if str(parent) == ".":
            return None
        parent = parent.parent


def literal_path(literal: str) -> str:
    """The path part of a literal: before any template hole, glob or query (Vite `?raw`)."""
    return re.split(r"\$\{|\*|\?", literal, maxsplit=1)[0]


COMMENT_LINE = re.compile(r"^\s*(//|/\*|\*|#)")


def resolve_existing(tree: Tree, base: str, rel: str) -> tuple[str, str] | None:
    """Resolve a relative literal against base: (target minus any implied extension, extension)."""
    clean = literal_path(rel)
    target = os.path.normpath(os.path.join(base, clean))
    if target.startswith(".."):
        return None
    for ext in IMPORT_EXTS if not clean.endswith("/") else ("",):
        if tree.exists(target + ext):
            return target, ext
    return None


def relocate(
    rules: list[Rule], plan: Plan, tree: Tree, base: str, new_base: str, literal: str
) -> str | None:
    """The literal naming the same target from new_base after the move; "" if it already does."""
    found = resolve_existing(tree, base, literal)
    if found is None:
        return None
    target, ext = found
    full = target + ext
    if full in plan.moves:
        mapped = plan.moves[full]
        mapped = mapped[: len(mapped) - len(ext)] if ext and mapped.endswith(ext) else mapped
    else:
        mapped = map_dir(rules, target) or target
    clean = literal_path(literal)
    if os.path.normpath(os.path.join(new_base or ".", clean)) == os.path.normpath(mapped):
        return ""
    rel = os.path.relpath(mapped, new_base or ".")
    if clean.endswith("/") and not rel.endswith("/"):
        rel += "/"
    if literal.startswith("./") and not rel.startswith("."):
        rel = "./" + rel
    return rel + literal[len(clean) :]


def relpath_findings(
    rules: list[Rule], tree: Tree, plan: Plan, only: set[str] | None = None
) -> list[Finding]:
    findings = []
    for path in sorted(tree.files):
        if (
            (only is not None and path not in only)
            or not scannable(path)
            or path not in plan.moves
        ):
            continue
        text = tree.read(path)
        if text is None or (
            ".." not in text and "readFileSync" not in text and "resolve(" not in text
        ):
            continue
        old_dir = str(PurePosixPath(path).parent)
        new_dir = str(PurePosixPath(plan.moves[path]).parent)
        pkg = package_dir(tree, path)
        new_pkg = (map_dir(rules, pkg) or pkg) if pkg is not None else None
        for lineno, line in enumerate(text.splitlines(), 1):
            if COMMENT_LINE.match(line):
                continue
            for m in JOIN.finditer(line):
                segs = [s.group(2) for s in SEG.finditer(m.group("segs"))]
                if ".." not in segs:
                    continue
                new = relocate(rules, plan, tree, old_dir, new_dir, "/".join(segs))
                if new:
                    quote = m.group("segs")[0]
                    new_segs = ", ".join(f"{quote}{s}{quote}" for s in new.rstrip("/").split("/"))
                    findings.append(Finding(path, lineno, m.group("segs"), new_segs))
            spans = [(m.group(2), "file") for m in LITERAL.finditer(line)]
            spans += [(m.group(2), "cwd") for m in CWD_CALL.finditer(line)]
            for literal, kind in spans:
                bases = [(old_dir, new_dir)]
                if pkg is not None and new_pkg is not None:
                    if kind == "file":
                        bases.append((pkg, new_pkg))
                    else:
                        bases.insert(0, (pkg, new_pkg))
                for base, new_base in bases:
                    new = relocate(rules, plan, tree, base, new_base, literal)
                    if new is None:
                        continue
                    if new:
                        findings.append(Finding(path, lineno, literal, new))
                    break
    return findings


def cmd_relpaths(args: argparse.Namespace, rules: list[Rule]) -> int:
    if args.before:
        return relpaths_after(args, rules)
    tree = Tree(args.repo, args.tree)
    plan = build_plan(rules, tree)
    refs = load_refs(args.refs)
    status = 0
    for finding in relpath_findings(rules, tree, plan):
        covered = finding.covered(refs, finding.file)
        print(f"{finding}{'' if covered else '  [no refs.toml edit]'}")
        status |= 0 if covered else 1
    return status


def relpaths_after(args: argparse.Namespace, rules: list[Rule]) -> int:
    before = Tree(args.repo, args.before)
    plan = build_plan(rules, before)
    old_of = {new: old for old, new in plan.moves.items()}
    now = Tree(args.repo, args.tree)
    status = 0
    for path in sorted(now.files):
        if not scannable(path):
            continue
        text = now.read(path)
        if text is None or ".." not in text:
            continue
        old_path = old_of.get(path, path)
        for lineno, line in enumerate(text.splitlines(), 1):
            if COMMENT_LINE.match(line):
                continue
            literals = [m.group(2) for m in LITERAL.finditer(line)]
            literals += [
                "/".join(s.group(2) for s in SEG.finditer(m.group("segs")))
                for m in JOIN.finditer(line)
            ]
            for literal in literals:
                if resolve_existing(now, str(PurePosixPath(path).parent), literal) is not None:
                    continue
                pkg = package_dir(now, path)
                if pkg is not None and resolve_existing(now, pkg, literal) is not None:
                    continue
                if (
                    resolve_existing(before, str(PurePosixPath(old_path).parent), literal)
                    is not None
                ):
                    print(f"lost target: {path}:{lineno} {literal}")
                    status = 1
    return status


# --- check-links --------------------------------------------------------------------------------

MD_LINK = re.compile(
    r"!?\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)|^\s*\[[^\]]+\]:\s*(\S+)", re.M
)
FENCE = re.compile(r"^(```|~~~).*?^\1", re.M | re.S)


def md_links(text: str) -> list[tuple[int, str]]:
    text = FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    text = re.sub(r"`[^`\n]*`", "", text)
    out = []
    for m in MD_LINK.finditer(text):
        link = m.group(1) or m.group(2)
        if re.match(r"^([a-z][\w+.-]*:|#|/|\{)", link, re.I):
            continue
        out.append((text.count("\n", 0, m.start()) + 1, link))
    return out


def cmd_check_links(args: argparse.Namespace, rules: list[Rule]) -> int:
    now = Tree(args.repo, None)
    before = Tree(args.repo, args.before) if args.before else None
    old_of = {}
    if before is not None:
        old_of = {new: old for old, new in build_plan(rules, before).moves.items()}
    broken = 0
    for path in sorted(now.files):
        if not path.endswith(".md") or now.is_symlink(path):
            continue
        text = now.read(path) or ""
        fixed = text
        for lineno, link in md_links(text):
            target = link.split("#")[0].split("?")[0]
            if not target:
                continue
            from urllib.parse import unquote

            resolved = os.path.normpath(
                os.path.join(str(PurePosixPath(path).parent), unquote(target))
            )
            if now.exists(resolved) or (args.repo / resolved).exists():
                continue
            if before is not None:
                old_path = old_of.get(path, path)
                old_target = os.path.normpath(
                    os.path.join(str(PurePosixPath(old_path).parent), unquote(target))
                )
                if not before.exists(old_target):
                    continue
                if args.fix:
                    mapped = (
                        map_path(rules, old_target)
                        if old_target in before.files
                        else map_dir(rules, old_target)
                    )
                    if mapped:
                        new = os.path.relpath(mapped, str(PurePosixPath(path).parent))
                        fixed = fixed.replace(f"]({link}", f"]({new}{link[len(target) :]}", 1)
                        continue
            print(f"{path}:{lineno} {link}")
            broken += 1
        if fixed != text:
            (args.repo / path).write_text(fixed)
    print(f"{broken} broken links")
    return 1 if broken else 0


# History and proposals keep the paths of their day.
PROSE_SKIP = re.compile(r"^(CHANGELOG\.md$|docs/(design|superpowers|specs)/|scripts/restructure/)")


def cmd_prose(args: argparse.Namespace, rules: list[Rule]) -> int:
    """Point paths named in Markdown text at their new place, if they existed before the move."""
    before = Tree(args.repo, args.before)
    roots = sorted({old.split("/")[0] for old, _new in build_plan(rules, before).moves.items()
                    if "/" in old and map_path(rules, old) != old})  # fmt: skip
    token = re.compile(rf"(?<![\w./@:\\-])(?:{'|'.join(map(re.escape, roots))})/[\w./-]*\w")
    changed = 0

    def new_path(match: re.Match[str]) -> str:
        old = match.group(0)
        if not before.exists(old):
            return old
        mapped = map_path(rules, old) if old in before.files else map_dir(rules, old)
        return mapped or old

    for rel in codemod_targets(args.repo, None, (".md",)):
        if PROSE_SKIP.match(rel):
            continue
        text = (args.repo / rel).read_text()
        new = token.sub(new_path, text)
        if new != text:
            (args.repo / rel).write_text(new)
            changed += 1
    print(f"rewrote paths in {changed} Markdown files")
    return 0


# --- codemods -----------------------------------------------------------------------------------


def load_labels(path: Path) -> set[str]:
    return set(path.read_text().split()) if path.exists() else set()


def codemod_targets(repo: Path, paths: list[str] | None, suffixes: tuple[str, ...]) -> list[str]:
    files = git(
        repo, "ls-files", "--cached", "--others", "--exclude-standard", "-z", *(paths or [])
    ).split("\0")
    out = []
    for rel in files:
        if not rel or rel.startswith(SELF_EXCLUDE) or "/db/migrations/" in f"/{rel}":
            continue
        name = PurePosixPath(rel).name
        if (rel.endswith(suffixes) or (name == "justfile" and ".sh" in suffixes)) and (
            repo / rel
        ).is_file():
            if not (repo / rel).is_symlink():
                out.append(rel)
    return out


DOTTED = re.compile(r"\bzof_neutral(?:\.\w+)+")


def codemod_module(
    repo: Path, src: str, dest: str, labels: set[str], paths: list[str] | None
) -> int:
    pattern = re.compile(rf"\bzof_neutral\.{re.escape(src)}\b")
    changed = 0
    for rel in codemod_targets(repo, paths, CODEMOD_SUFFIXES):
        path = repo / rel
        text = path.read_text()
        if f"zof_neutral.{src}" not in text:
            continue

        def sub(m: re.Match[str], text: str = text) -> str:
            token = DOTTED.match(text, m.start())
            if token and token.group(0) in labels:
                return m.group(0)
            return f"zof_neutral.{dest}"

        new = pattern.sub(sub, text)
        if new != text:
            path.write_text(new)
            changed += 1
    print(f"rewrote zof_neutral.{src} -> zof_neutral.{dest} in {changed} files")
    return 0


def top_level_names(path: Path) -> set[str]:
    import ast

    names: set[str] = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        names.add(sub.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
    return names


def package_root(repo: Path) -> Path:
    for candidate in ("packages/neutral/src/zof_neutral", "zof_neutral"):
        if (repo / candidate).is_dir():
            return repo / candidate
    raise SystemExit("no zof_neutral package in this checkout")


def codemod_attr_only(repo: Path, src: str, dest: str, paths: list[str] | None) -> int:
    pkg = package_root(repo)
    module_file = next(
        (
            p
            for p in (pkg / f"{dest.replace('.', '/')}.py", pkg / f"{src.replace('.', '/')}.py")
            if p.is_file()
        ),
        None,
    )
    if module_file is None:
        return fail(f"cannot find the module file for {dest} or {src}")
    names = top_level_names(module_file) - {"__name__"}
    old, new = f"zof_neutral.{src}", f"zof_neutral.{dest}"
    from_import = re.compile(rf"^(\s*from\s+){re.escape(old)}(\s+import\b)", re.M)
    dotted = re.compile(rf"""(["']){re.escape(old)}\.(\w+)""")
    pair = re.compile(rf"""(["']){re.escape(old)}\1(\s*,\s*["'](\w+)["'])""")
    changed = 0
    for rel in codemod_targets(repo, paths, (".py", ".pyi")):
        path = repo / rel
        text = path.read_text()
        if old not in text:
            continue
        new_text = from_import.sub(rf"\g<1>{new}\g<2>", text)
        new_text = dotted.sub(
            lambda m: f"{m.group(1)}{new}.{m.group(2)}" if m.group(2) in names else m.group(0),
            new_text,
        )
        new_text = pair.sub(
            lambda m: (
                f"{m.group(1)}{new}{m.group(1)}{m.group(2)}" if m.group(3) in names else m.group(0)
            ),
            new_text,
        )
        if new_text != text:
            path.write_text(new_text)
            changed += 1
    print(f"rewrote attribute uses of {old} -> {new} in {changed} files")
    return 0


def module_exists(repo: Path, dotted: str) -> bool:
    base = repo / dotted.replace(".", "/")
    # The .pyi stub counts: some modules (_build_info.py) are only written at build time.
    return (
        base.with_suffix(".py").is_file()
        or base.with_suffix(".pyi").is_file()
        or (base / "__init__.py").is_file()
    )


def codemod_root(repo: Path, src: str, dest: str, paths: list[str] | None) -> int:
    esc = re.escape(src)
    shell_m = re.compile(rf"(?<![\w.])(-m\s+){esc}(?=\.)")
    prefilter = re.compile(rf"(?<![\w.]){esc}\.|\b(?:import|from)\s+{esc}\b")
    changed = 0
    warnings = []
    for rel in codemod_targets(repo, paths, ROOT_CODEMOD_SUFFIXES):
        path = repo / rel
        text = path.read_text()
        if not prefilter.search(text):
            continue
        if rel.endswith(".py"):
            new_text, bare = _codemod_root_python(repo, text, src, dest)
            warnings += [
                f"{rel}:{line}: bare `import {src}...` binds `{src}`; edit by hand"
                for line in bare
            ]
        else:
            new_text = shell_m.sub(rf"\g<1>{dest}", text)
        if new_text != text:
            path.write_text(new_text)
            changed += 1
    for warning in warnings:
        print(warning)
    print(f"rewrote {src} -> {dest} in {changed} files")
    return 1 if warnings else 0


def _codemod_root_python(repo: Path, text: str, src: str, dest: str) -> tuple[str, list[int]]:
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return text, []
    edits: list[tuple[int, int, int, str]] = []  # (row, col_start, col_end, replacement)
    bare: list[int] = []
    starts = {tokenize.NEWLINE, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}
    for i, tok in enumerate(tokens):
        if (
            tok.type == tokenize.NAME
            and tok.string in ("from", "import")
            and (i == 0 or tokens[i - 1].type in starts or tokens[i - 1].string == ";")
        ):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else None
            if nxt and nxt.type == tokenize.NAME and nxt.string == src:
                after = tokens[i + 2] if i + 2 < len(tokens) else None
                if tok.string == "import":
                    j = i + 2
                    while (
                        j < len(tokens)
                        and tokens[j].type not in (tokenize.NEWLINE, tokenize.NL)
                        and tokens[j].string not in (",", "as")
                    ):
                        j += 1
                    if j >= len(tokens) or tokens[j].string != "as":
                        bare.append(tok.start[0])
                        continue
                if after is not None and (
                    after.string in (".", "import") or tok.string == "import"
                ):
                    edits.append((nxt.start[0], nxt.start[1], nxt.end[1], dest))
        elif tok.type == tokenize.STRING:
            body = tok.string
            quote_at = len(body) - len(body.lstrip("rRbBuUfF"))
            prefix, literal = body[:quote_at], body[quote_at:]
            if prefix or literal[:3] in ('"""', "'''"):
                continue
            inner = literal[1:-1]
            if (
                inner.startswith(src + ".")
                and re.fullmatch(r"[\w.]+", inner)
                and module_exists(repo, inner)
            ):
                edits.append((tok.start[0], tok.start[1] + 1, tok.start[1] + 1 + len(src), dest))
            elif re.search(rf"(?<![\w.])-m\s+{re.escape(src)}\.", inner):
                new_inner = re.sub(
                    rf"(?<![\w.])(-m\s+){re.escape(src)}(?=\.)", rf"\g<1>{dest}", inner
                )
                edits.append((tok.start[0], tok.start[1] + 1, tok.end[1] - 1, new_inner))
    lines = text.splitlines(keepends=True)
    for row, start, end, replacement in sorted(edits, reverse=True):
        line = lines[row - 1]
        lines[row - 1] = line[:start] + replacement + line[end:]
    return "".join(lines), bare


def cmd_codemod(args: argparse.Namespace, _rules: list[Rule]) -> int:
    if args.from_root:
        if not args.to_root:
            return fail("--from-root needs --to-root")
        return codemod_root(args.repo, args.from_root, args.to_root, args.paths)
    if not (args.from_mod and args.to_mod):
        return fail("codemod needs --from and --to (or --from-root and --to-root)")
    if args.attr_only:
        return codemod_attr_only(args.repo, args.from_mod, args.to_mod, args.paths)
    return codemod_module(
        args.repo, args.from_mod, args.to_mod, load_labels(args.labels), args.paths
    )


# --- generated data -----------------------------------------------------------------------------

QUOTED_DOTTED = re.compile(r"""["'`](zof_neutral(?:\.\w+)+)["'`]""")


def cmd_labels(args: argparse.Namespace, _rules: list[Rule]) -> int:
    repo = args.repo
    pkg_parent = package_root(repo).parent
    labels: set[str] = set()
    for rel in codemod_targets(repo, None, CODEMOD_SUFFIXES):
        for m in QUOTED_DOTTED.finditer((repo / rel).read_text(errors="replace")):
            parts = m.group(1).split(".")
            if not module_exists(pkg_parent, ".".join(parts[:2])):
                labels.add(m.group(1))
    return write_out(args.out, sorted(labels))


ARITH_ROOTS = ("zof_neutral/", "tests/", "dev/", "packages/neutral/", "scripts/dev/")


def cmd_arith(args: argparse.Namespace, _rules: list[Rule]) -> int:
    hits = []
    for rel in codemod_targets(args.repo, None, (".py",)):
        if not rel.startswith(ARITH_ROOTS):
            continue
        text = (args.repo / rel).read_text(errors="replace")
        if "__file__" in text and ("parents[" in text or ".parent.parent" in text):
            hits.append(rel)
    return write_out(args.out, sorted(hits))


def write_out(out: str, lines: list[str]) -> int:
    body = "".join(f"{line}\n" for line in lines)
    if out == "-":
        sys.stdout.write(body)
    else:
        Path(out).write_text(body)
        print(f"wrote {len(lines)} entries to {out}", file=sys.stderr)
    return 0


# --- cli ----------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", type=Path, help="checkout to read or change (default: the current git root)"
    )
    parser.add_argument("--rules", type=Path, default=HERE / "rules.toml")
    parser.add_argument("--refs", type=Path, default=HERE / "refs.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check", help="every tracked file maps exactly once")
    p.add_argument("--tree", help="commit to check (default: the working tree)")
    p = sub.add_parser("plan", help="print old<TAB>new for every file")
    p.add_argument("--tree")
    p = sub.add_parser("map-path", help="print the new path of each OLD path")
    p.add_argument("paths", nargs="+")
    sub.add_parser("apply", help="git mv the checkout into the new layout")
    p = sub.add_parser(
        "drift", help="report what dev added since SINCE that the map or refs.toml miss"
    )
    p.add_argument("--since", required=True)
    p.add_argument("--tree")
    p = sub.add_parser("refs", help="apply or verify the refs.toml path edits")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--check", action="store_true")
    p.add_argument("--only-changed-files", metavar="REF", help="limit to files changed since REF")
    p = sub.add_parser("relpaths", help="relative paths whose meaning the move changes")
    p.add_argument("--tree")
    p.add_argument("--before", help="after the move: the pre-move commit; fail on lost targets")
    p = sub.add_parser("check-links", help="relative markdown links resolve")
    p.add_argument("--before", help="pre-move commit: only report links the move broke")
    p.add_argument(
        "--fix", action="store_true", help="with --before, rewrite links the move broke"
    )
    p = sub.add_parser("prose", help="rewrite old paths named in Markdown text")
    p.add_argument("--before", required=True, help="pre-move commit")
    p = sub.add_parser("codemod", help="rewrite dotted module paths")
    p.add_argument("--from", dest="from_mod")
    p.add_argument("--to", dest="to_mod")
    p.add_argument("--attr-only", action="store_true")
    p.add_argument("--from-root")
    p.add_argument("--to-root")
    p.add_argument("--labels", type=Path, default=HERE / "stored_labels.txt")
    p.add_argument("--paths", nargs="*")
    p = sub.add_parser("labels", help="regenerate stored_labels.txt")
    p.add_argument("--out", default=str(HERE / "stored_labels.txt"))
    p = sub.add_parser("arith", help="regenerate file_arith.txt")
    p.add_argument("--out", default=str(HERE / "file_arith.txt"))

    args = parser.parse_args(argv)
    if args.repo is None:
        args.repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    args.repo = args.repo.resolve()
    rules = load_rules(args.rules)
    commands = {
        "check": cmd_check,
        "plan": cmd_plan,
        "map-path": cmd_map_path,
        "apply": cmd_apply,
        "drift": cmd_drift,
        "refs": cmd_refs,
        "relpaths": cmd_relpaths,
        "check-links": cmd_check_links,
        "prose": cmd_prose,
        "codemod": cmd_codemod,
        "labels": cmd_labels,
        "arith": cmd_arith,
    }
    return commands[args.cmd](args, rules)


if __name__ == "__main__":
    sys.exit(main())
