"""Replay one grouping stage: move modules inside ``zof_neutral`` and point every use at them.

A stage is ``groups/<nn>-<name>.toml``. Nothing is edited by hand, so the stages replay on any
``dev`` commit:

    [modules]                 # old dotted path = new dotted path, both below zof_neutral
    process_logging = "telemetry.process_logging"
    [[edit]]                  # exact text edits for what the rewrite can't see, applied last
    file = "packages/neutral/src/zof_neutral/telemetry/__init__.py"
    old = "..."
    new = "..."
    [[keep]]                  # files whose old names are right as they stand
    file = "..."
    why = "..."
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = "packages/neutral/src/zof_neutral"
TABLE = f"{PKG}/_moved_modules.py"
TEXT_SUFFIXES = (
    ".py", ".pyi", ".md", ".toml", ".yaml", ".yml", ".json", ".sh", ".ini", ".cfg", ".js",
    ".cjs", ".mjs", ".ts", ".tsx", ".rs", ".txt", ".proto", ".service", ".html",
)  # fmt: skip
NEVER = re.compile(
    r"^(LICENSE|NOTICE|CHANGELOG\.md|uv\.lock|pnpm-lock\.yaml)$"
    r"|^scripts/restructure/|^scripts/rename_to_zof_neutral\.py$"
    r"|/db/migrations/versions/|/_moved_modules\.py$|/tests/restructure/"
)

# The only imports Rewriter.imports has to parse for: relative ones, or a module off its package.
RELATIVE = re.compile(r"^\s*from\s+\.", re.M)
FROM = re.compile(r"^\s*from\s+(?:\.|zof_neutral\b)", re.M)


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def dotted_files(module: str) -> tuple[Path, Path]:
    base = Path(PKG, *module.split("."))
    return base.with_suffix(".py"), base


def move(old: str, new: str) -> None:
    source_file, source_dir = dotted_files(old)
    target_file, target_dir = dotted_files(new)
    if source_file.is_file():
        source, target = source_file, target_file
    elif (source_dir / "__init__.py").is_file():
        source, target = source_dir, target_dir
    else:
        raise SystemExit(f"{old}: no such module")
    if target.exists():
        raise SystemExit(f"{new}: already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent != Path(PKG) and not (target.parent / "__init__.py").exists():
        (target.parent / "__init__.py").write_text("")
        git("add", str(target.parent / "__init__.py"))
    git("mv", str(source), str(target))


class Rewriter:
    def __init__(self, modules: dict[str, str], labels: set[str], sources: set[str]) -> None:
        self.modules = modules
        self.labels = labels
        self.sources = sources  # every module name before the move
        alternatives = "|".join(re.escape(m) for m in sorted(modules, key=len, reverse=True))
        self.dotted = re.compile(rf"\bzof_neutral\.({alternatives})\b(?!-)")
        paths = "|".join(
            re.escape(m.replace(".", "/")) for m in sorted(modules, key=len, reverse=True)
        )
        tails = "|".join(re.escape(m.rpartition(".")[2]) for m in modules)
        self.hint = re.compile(rf"\b(?:{tails})\b")
        self.path = re.compile(rf"(?<![\w-])zof_neutral/({paths})(?=\.py\b|/)")

    def map(self, dotted: str) -> str:
        """Map a module path below the package, longest moved prefix first."""
        parts = dotted.split(".")
        for end in range(len(parts), 0, -1):
            head = ".".join(parts[:end])
            if head in self.modules:
                return ".".join([self.modules[head], *parts[end:]])
        return dotted

    def text(self, text: str) -> str:
        def dotted(match: re.Match[str]) -> str:
            token = re.compile(r"zof_neutral(?:\.\w+)+").match(text, match.start())
            if token and token.group(0) in self.labels:
                return match.group(0)
            return f"zof_neutral.{self.modules[match.group(1)]}"

        def path(match: re.Match[str]) -> str:
            old = match.group(1).replace("/", ".")
            return "zof_neutral/" + self.modules[old].replace(".", "/")

        return self.path.sub(path, self.dotted.sub(dotted, text))

    def imports(self, text: str, before: str | None, is_package: bool) -> str:
        """Rewrite imports a dotted search can't see: relative ones and ``from pkg import mod``.

        ``before`` is the file's own module path before the move, or None outside the package.
        """
        moves = before is not None and self.map(before) != before
        if not (self.hint.search(text) and FROM.search(text)) and not (
            moves and RELATIVE.search(text)
        ):
            return text
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return text
        edits: list[tuple[int, int, int, int, str]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level:
                if before is None:
                    continue
                anchor = before.split(".") if before else []
                anchor = anchor[: len(anchor) - (node.level - (1 if is_package else 0))]
                base = ".".join([*anchor, *(node.module.split(".") if node.module else [])])
                unmoved = self.map(before) == before
                if not unmoved and self._moves_along(before, base, node.names):
                    continue
            elif node.module == "zof_neutral" or (node.module or "").startswith("zof_neutral."):
                base = (node.module or "")[len("zof_neutral") :].lstrip(".")
                unmoved = True
            else:
                continue
            groups: dict[str, list[ast.alias]] = {}
            changed = False
            for alias in node.names:
                child = f"{base}.{alias.name}".lstrip(".")
                if child in self.sources and self.map(child) != child:
                    home, _, name = self.map(child).rpartition(".")
                    bound = ast.alias(
                        name, alias.asname or (None if name == alias.name else alias.name)
                    )
                    groups.setdefault(home, []).append(bound)
                    changed = True
                else:
                    groups.setdefault(self.map(base), []).append(alias)
                    changed = changed or self.map(base) != base
            if not changed and (not node.level or unmoved):
                continue
            indent = " " * node.col_offset
            lines = []
            for home, names in groups.items():
                listed = ", ".join(a.name + (f" as {a.asname}" if a.asname else "") for a in names)
                module = f"zof_neutral.{home}" if home else "zof_neutral"
                lines.append(f"from {module} import {listed}")
            assert node.end_lineno is not None and node.end_col_offset is not None
            comment = self._comments(text, node)
            edits.append(
                (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset,
                 f"\n{indent}".join(lines) + comment)
            )  # fmt: skip
        source = text.splitlines(keepends=True)
        for line, col, end_line, end_col, new in sorted(edits, reverse=True):
            # ast columns count UTF-8 bytes.
            head = source[line - 1].encode()[:col].decode()
            tail = source[end_line - 1].encode()[end_col:].decode()
            source[line - 1 : end_line] = [head + new + tail]
        return "".join(source)

    def _moves_along(self, before: str, base: str, names: list[ast.alias]) -> bool:
        """Whether a relative import stays right because both ends moved with one package."""
        for old, new in self.modules.items():
            if before == old or before.startswith(old + "."):
                ends = [base, *(f"{base}.{alias.name}" for alias in names)]
                return self.map(before) == new + before[len(old) :] and all(
                    (end == old or end.startswith(old + "."))
                    and self.map(end) == new + end[len(old) :]
                    for end in ends
                )
        return False

    @staticmethod
    def _comments(text: str, node: ast.ImportFrom) -> str:
        assert node.end_lineno is not None
        if node.end_lineno == node.lineno:
            return ""
        found = [
            line.partition("#")[2].strip()
            for line in text.splitlines()[node.lineno - 1 : node.end_lineno]
            if "#" in line
        ]
        return f"  # {'; '.join(dict.fromkeys(found))}" if found else ""


def module_of(rel: str) -> tuple[str | None, bool]:
    if not rel.startswith(PKG + "/") or not rel.endswith((".py", ".pyi")):
        return None, False
    parts = list(Path(rel).relative_to(PKG).with_suffix("").parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def load_table() -> dict[str, str]:
    scope: dict[str, object] = {}
    exec(Path(TABLE).read_text().split("# --- finder")[0], scope)
    table = scope["MOVED_MODULES"]
    assert isinstance(table, dict)
    return table


def write_table(modules: dict[str, str]) -> None:
    text = Path(TABLE).read_text()
    table = {
        old: modules.get(new.removeprefix("zof_neutral.")) or new.removeprefix("zof_neutral.")
        for old, new in load_table().items()
    }
    merged = {f"zof_neutral.{old}": new for old, new in modules.items()}
    for old, new in table.items():
        merged.setdefault(old, new)
    rows = "".join(f'    "{old}": "zof_neutral.{merged[old]}",\n' for old in sorted(merged))
    start = text.index("MOVED_MODULES: dict[str, str] = {")
    end = text.index("}\n", start) + 2
    Path(TABLE).write_text(
        f"{text[:start]}MOVED_MODULES: dict[str, str] = {{\n{rows}}}\n{text[end:]}"
    )


def run(stage_path: Path) -> int:
    stage = tomllib.loads(stage_path.read_text())
    modules: dict[str, str] = stage.get("modules", {})
    if modules:
        if Path(git("rev-parse", "--show-toplevel").strip()) != Path.cwd():
            raise SystemExit("run from the checkout root")
        sources = {
            name
            for rel in git("ls-files", "-z", "--", PKG).split("\0")
            if (name := module_of(rel)[0])
        }
        arith = set((HERE / "file_arith.txt").read_text().split())
        for old, new in modules.items():
            moved = [str(dotted_files(old)[0]), str(dotted_files(old)[1]) + "/"]
            depth_changes = old.count(".") != new.count(".")
            hit = [f for f in arith if f == moved[0] or f.startswith(moved[1])]
            allowed = {k["file"] for k in stage.get("depth_ok", [])}
            if depth_changes and set(hit) - allowed:
                raise SystemExit(
                    f"{old}: depth changes but {sorted(set(hit) - allowed)} count parents"
                )
        for old, new in modules.items():
            move(old, new)
        labels = set((HERE / "stored_labels.txt").read_text().split())
        rewriter = Rewriter(modules, labels, sources)
        reverse = {new: old for old, new in modules.items()}
        keep = {k["file"] for k in stage.get("keep", [])}
        changed = 0
        for rel in git("ls-files", "-z").split("\0"):
            path = Path(rel)
            if not rel or NEVER.search(rel) or rel in keep or path.is_symlink():
                continue
            if path.suffix not in TEXT_SUFFIXES and path.name not in {
                "justfile",
                "Dockerfile",
                "verify-env",
            }:
                continue
            text = path.read_text(errors="surrogateescape")
            new_text = text
            if path.suffix in {".py", ".pyi"}:
                after, is_package = module_of(rel)
                before = after
                if after is not None:
                    back = Rewriter(reverse, set(), set()).map(after)
                    before = back
                new_text = rewriter.imports(new_text, before, is_package)
            new_text = rewriter.text(new_text)
            if new_text != text:
                path.write_text(new_text, errors="surrogateescape")
                changed += 1
        write_table(modules)
        print(f"{stage_path.stem}: {len(modules)} moves, {changed} files rewritten")
    for edit in stage.get("edit", []):
        path = Path(edit["file"])
        text = path.read_text()
        if edit["old"] not in text:
            raise SystemExit(f"{edit['file']}: no match for {edit['old'][:80]!r}")
        path.write_text(text.replace(edit["old"], edit["new"]))
    return 0


def residue() -> int:
    """Old names left anywhere outside the table, labels, history and the stages' keep lists."""
    table = load_table()
    keep = {
        k["file"]
        for path in sorted((HERE / "groups").glob("*.toml"))
        for k in tomllib.loads(path.read_text()).get("keep", [])
    }
    labels = set((HERE / "stored_labels.txt").read_text().split())
    names = "|".join(re.escape(old) for old in sorted(table, key=len, reverse=True))
    pattern = re.compile(rf"\b(?:{names})\b(?!-)") if names else None
    found = 0
    for rel in git("ls-files", "-z").split("\0"):
        path = Path(rel)
        if not rel or not pattern or NEVER.search(rel) or rel in keep or path.is_symlink():
            continue
        if path.suffix not in TEXT_SUFFIXES:
            continue
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            for match in pattern.finditer(line):
                token = re.compile(r"zof_neutral(?:\.\w+)+").match(line, match.start())
                if not (token and token.group(0) in labels):
                    print(f"{rel}:{number}: {match.group(0)}")
                    found += 1
    print(f"{found} old names left")
    return 1 if found else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", nargs="?", type=Path)
    parser.add_argument("--residue", action="store_true", help="list old names still in use")
    parser.add_argument("--reset", action="store_true", help="empty the moved-modules table")
    args = parser.parse_args()
    if args.reset:
        text = Path(TABLE).read_text()
        start = text.index("MOVED_MODULES: dict[str, str] = {")
        end = text.index("}\n", start) + 2
        Path(TABLE).write_text(f"{text[:start]}MOVED_MODULES: dict[str, str] = {{}}\n{text[end:]}")
        return 0
    if args.residue:
        return residue()
    if args.stage is None:
        parser.error("name a stage file or pass --residue")
    return run(args.stage)


if __name__ == "__main__":
    sys.exit(main())
