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
    [[old_ok]]                # one old name that must stay in one file, on lines holding ``near``
    file = "..."
    name = "zof_neutral.git_credential_github"
    near = "..."              # optional
    why = "..."
    [[write]]                 # a new file, written before the moves are rewritten
    file = "..."
    text = "..."
    labels = ["..."]          # strings that only look like a module, such as entry-point groups
    [package]                 # a module that becomes a package holding it: cli.py -> cli/app.py
    cli = "app"
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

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
    r"|/tests/scripts/test_restructure_"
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
    def __init__(
        self,
        modules: dict[str, str],
        labels: set[str],
        sources: set[str],
        old_ok: list[dict[str, str]] | None = None,
    ) -> None:
        self.old_ok = old_ok or []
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
        self.path = re.compile(
            rf"(?<![\w-])zof_neutral/({paths})(?=\.py\b|/|[`'\")\s,;:]|$)", re.M
        )
        # "src" / "zof_neutral" / "chat.py": only under src, as tests also build fake old trees.
        self.joined = re.compile(
            r"""(["'])src\1(\s*[,/]\s*)(["'])zof_neutral\3((?:\s*[,/]\s*["'][\w.]+["'])+)"""
        )

    def map(self, dotted: str) -> str:
        """Map a module path below the package, longest moved prefix first."""
        parts = dotted.split(".")
        for end in range(len(parts), 0, -1):
            head = ".".join(parts[:end])
            if head in self.modules:
                return ".".join([self.modules[head], *parts[end:]])
        return dotted

    def text(self, text: str, rel: str = "") -> str:
        here = [entry for entry in self.old_ok if entry["file"] == rel]

        def dotted(match: re.Match[str]) -> str:
            if here and stays(here, text, match.start(), match.group(0)):
                return match.group(0)
            token = re.compile(r"zof_neutral(?:\.\w+)+").match(text, match.start())
            if token and token.group(0) in self.labels:
                return match.group(0)
            return f"zof_neutral.{self.modules[match.group(1)]}"

        def path(match: re.Match[str]) -> str:
            old = match.group(1).replace("/", ".")
            return "zof_neutral/" + self.modules[old].replace(".", "/")

        def joined(match: re.Match[str]) -> str:
            parts = re.findall(r"""["']([\w.]+)["']""", match.group(4))
            stem = [*parts[:-1], parts[-1].removesuffix(".py")]
            new = self.map(".".join(stem)).split(".")
            if new == stem or ("." in parts[-1] and not parts[-1].endswith(".py")):
                return match.group(0)
            if parts[-1].endswith(".py"):
                new[-1] += ".py"
            quote, sep = match.group(1), match.group(2)
            return f"{quote}src{quote}{sep}" + sep.join(
                f"{quote}{part}{quote}" for part in ["zof_neutral", *new]
            )

        return self.joined.sub(joined, self.path.sub(path, self.dotted.sub(dotted, text)))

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


def stays(entries: list[dict[str, str]], text: str, at: int, name: str) -> bool:
    """Whether the old *name* at offset *at* is one a stage keeps on purpose."""
    end = text.find("\n", at)
    line = text[text.rfind("\n", 0, at) + 1 : end if end != -1 else len(text)]
    return any(e["name"] == name and e.get("near", "") in line for e in entries)


def split_package(module: str, inner: str, files: list[str]) -> None:
    """Turn ``<module>.py`` into ``<module>/<inner>.py`` and point attribute uses at it."""
    source, target = Path(PKG, f"{module}.py"), Path(PKG, module, f"{inner}.py")
    if target.parent.exists():
        raise SystemExit(f"{module}: already a package")
    target.parent.mkdir()
    git("mv", str(source), str(target))
    use_inner_module(module, inner, files)


def use_inner_module(module: str, inner: str, files: list[str], only: bool = False) -> None:
    """Point attribute uses of a split module at the module that now holds them.

    ``python -m zof_neutral.<module>`` and the console script keep naming the package.
    """
    here = str(HERE.parent.parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    from scripts.restructure import move_map

    paths = files if only else None
    if move_map.codemod_attr_only(Path.cwd(), module, f"{module}.{inner}", paths):
        raise SystemExit(f"{module}: could not rewrite its uses")
    old, new = f"zof_neutral.{module}", f"zof_neutral.{module}.{inner}"
    renamed = re.compile(rf"^(\s*)import {re.escape(old)} as (\w+)", re.M)
    inline = re.compile(
        rf"\bfrom zof_neutral import {module}(?: as (\w+))?(?=\s*(?:$|[;\\\"']|#))", re.M
    )
    quoted = re.compile(rf"(?<=[\s;\"'])from {re.escape(old)} import\b")
    path = re.compile(rf"(?<![\w-])zof_neutral/{module}\.py\b")
    for rel in files:
        file = Path(rel)
        if file.suffix not in TEXT_SUFFIXES or NEVER.search(rel) or not file.is_file():
            continue
        text = file.read_text(errors="surrogateescape")
        after = renamed.sub(rf"\1import {new} as \2", text)
        after = inline.sub(lambda m: f"from {old} import {inner} as {m.group(1) or module}", after)
        after = path.sub(
            f"zof_neutral/{module}/{inner}.py", quoted.sub(f"from {new} import", after)
        )
        if after != text:
            file.write_text(after, errors="surrogateescape")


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
    for module, inner in stage.get("package", {}).items():
        tracked = [rel for rel in git("ls-files", "-z").split("\0") if rel]
        split_package(module, inner, [r for r in tracked if not Path(r).is_symlink()])
    for new_file in stage.get("write", []):
        path = Path(new_file["file"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new_file["text"])
        git("add", str(path))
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
        labels = set((HERE / "stored_labels.txt").read_text().split()) | set(
            stage.get("labels", [])
        )
        rewriter = Rewriter(modules, labels, sources, stage.get("old_ok"))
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
            new_text = rewriter.text(new_text, rel)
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
    stages = load_stages()
    keep = {k["file"] for stage in stages for k in stage.get("keep", [])}
    old_ok = [entry for stage in stages for entry in stage.get("old_ok", [])]
    labels = set((HERE / "stored_labels.txt").read_text().split())
    labels |= {label for stage in stages for label in stage.get("labels", [])}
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
                if not (token and token.group(0) in labels) and not any(
                    e["file"] == rel and e["name"] == match.group(0) and e.get("near", "") in line
                    for e in old_ok
                ):
                    print(f"{rel}:{number}: {match.group(0)}")
                    found += 1
    print(f"{found} old names left")
    return 1 if found else 0


def load_stages() -> list[dict[str, Any]]:
    return [tomllib.loads(p.read_text()) for p in sorted((HERE / "groups").glob("*.toml"))]


def table_map() -> dict[str, str]:
    """Every move so far, old to new, both below ``zof_neutral``."""
    prefix = "zof_neutral."
    return {
        old.removeprefix(prefix): new.removeprefix(prefix) for old, new in load_table().items()
    }


def place(rel: str) -> str:
    """Where a file added at its old module path belongs now."""
    name, is_package = module_of(rel)
    stages = load_stages()
    if name is None:
        return rel
    for stage in stages:
        for module, inner in stage.get("package", {}).items():
            if name == module and not is_package:
                return f"{PKG}/{module}/{inner}.py"
    new = Rewriter(table_map(), set(), set()).map(name)
    tail = "/__init__" if is_package else ""
    return f"{PKG}/{new.replace('.', '/')}{tail}{Path(rel).suffix}"


def carry(files: list[str], added: set[str]) -> int:
    """Point the *files* a branch changed at the moved modules. *added* ones are new on it."""
    stages = load_stages()
    moves = table_map()
    if not moves:
        return 0
    for stage in stages:
        for module, inner in stage.get("package", {}).items():
            use_inner_module(module, inner, files, only=True)
    labels = set((HERE / "stored_labels.txt").read_text().split())
    labels |= {label for stage in stages for label in stage.get("labels", [])}
    old_ok = [entry for stage in stages for entry in stage.get("old_ok", [])]
    rewriter = Rewriter(moves, labels, set(moves), old_ok)
    back = Rewriter({new: old for old, new in moves.items()}, set(), set())
    for rel in files:
        path = Path(rel)
        if NEVER.search(rel) or path.suffix not in TEXT_SUFFIXES or not path.is_file():
            continue
        text = new_text = path.read_text(errors="surrogateescape")
        if path.suffix in {".py", ".pyi"}:
            now, is_package = module_of(rel)
            before = back.map(now) if now is not None and rel in added else now
            new_text = rewriter.imports(new_text, before, is_package)
        new_text = rewriter.text(new_text, rel)
        if new_text != text:
            path.write_text(new_text, errors="surrogateescape")
            print(f"updated module names in {rel}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", nargs="?", type=Path)
    parser.add_argument("--residue", action="store_true", help="list old names still in use")
    parser.add_argument(
        "--place", metavar="FILE", help="print where a file added on a branch goes"
    )
    parser.add_argument("--carry", nargs="*", metavar="FILE", help="update files a branch changed")
    parser.add_argument("--added", nargs="*", default=[], metavar="FILE", help="with --carry")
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
    if args.place:
        print(place(args.place))
        return 0
    if args.carry is not None:
        return carry(args.carry, set(args.added))
    if args.stage is None:
        parser.error("name a stage file or pass --residue")
    return run(args.stage)


if __name__ == "__main__":
    sys.exit(main())
