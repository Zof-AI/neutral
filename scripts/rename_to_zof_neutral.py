"""Rename the upstream project name to Zof Neutral across the tree (paths and contents).

Idempotent: re-run it after a rebase to rename what new upstream-named code brought in.
Old names are built from fragments so this file never matches its own search.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_O = "om" + "ni"
_G = "gent"
OG = _O + _G  # lowercase old name
CAP = OG.capitalize()
UP = OG.upper()

# Files copied byte for byte (Apache-2.0 section 4), this script, and the bundle aliases.
# Legacy load-time aliases for stored bundles hold the two old names on purpose.
SKIP_FILES = {
    "LICENSE",
    "NOTICE",
    "scripts/rename_to_zof_neutral.py",
    "packages/neutral/src/zof_neutral/spec/legacy_names.py",
}

# Applied migrations (immutable): they move with the package, and only their imports of
# it change, so existing databases replay the exact DDL and data they already ran.
_MIGRATIONS_DIR = re.compile(rf"^(?:{OG}|zof_neutral)/db/migrations/versions/")


def _rewrite_migration_imports(text: str) -> str:
    return re.sub(rf"(?m)^(\s*(?:from|import) ){OG}\.", r"\1zof_neutral.", text)


# Other services' names that must not change; matches are restored verbatim.
KEEP_PATTERNS: list[str] = [
    rf"api/2\.0/{OG}s?(?![\w-])",  # Databricks platform API routes
    rf"%2Fapi%2F2\.0%2F{OG}s?(?![\w-])",
    rf"/ml/{OG}s?(?![\w-])",
    rf"databricks\.com/{OG}(?![\w-])",  # the Databricks workspace UI mount
    rf'WORKSPACE_UI_PATH = "/{OG}"',
    rf"%2Fml%2F{OG}s?(?![\w-])",
    rf"(?i:x-databricks-{OG}-slice-key)",  # Databricks routing header
    rf"(?i:http_x_databricks_{OG}_slice_key)",  # its NGINX variable
    rf"{OG}_slice_key",  # its WebSocket query param
    rf"(?i:{_O}box)",  # Chrome's address bar
    rf"(?i:{_O}(?:present|scien|potent|channel|vor))\w*",  # English words
    rf"isaac {_O}\b",  # an external launcher's subcommand, and its argv forms below
    rf'"isaac",\s*"{_O}"',
    rf'prefixArgs(?:: \[|: |\[0\] === )"{_O}"',
    rf'prefixArgs:\\s\*\\\["{_O}"',
]

_KEEP_RE = re.compile("|".join(f"(?:{p})" for p in KEEP_PATTERNS))

# The Databricks workspace mounts the web UI at /<old name> (https://<ws>/...): a platform
# route like /ml/..., so it keeps its name. Our Slack app's own slash command does not.
_MOUNT_END = r"(?![\w.-])"
_MOUNT_LEFT = (
    ".com",
    ".net",
    ".org",
    ".dev",
    ".io",
    ".test",
    ".example",
    "<ws>",
    "localhost",
    "ORIGIN}",
    "origin}",
    "Origin}",
    "WORKSPACE}",
    "SERVER}",
    "OTHER}",
    "workspace ",
    "workspace ``",
)
_WORKSPACE_MOUNT = [
    *(rf"(?<={re.escape(left)})/{OG}{_MOUNT_END}" for left in _MOUNT_LEFT),
    *(rf"(?<=:{chr(92)}d{{{n}}})/{OG}{_MOUNT_END}" for n in (2, 3, 4, 5)),
]
_QUOTED_MOUNT = rf"(?<=[\"'`])/{OG}(?=[\"'`?#]|/(?:c/|\?|[\"'`]|auth/|settings/|canvas/))"
_SLACK_MOUNT = rf"/{OG}(?=/c/)"
_MOUNT_RE = re.compile("|".join(f"(?:{p})" for p in [*_WORKSPACE_MOUNT, _QUOTED_MOUNT]))
_SLACK_MOUNT_RE = re.compile("|".join(f"(?:{p})" for p in [*_WORKSPACE_MOUNT, _SLACK_MOUNT]))

_KEBAB_EXTS = (
    "yaml|yml|toml|json|jsonc|log|db|sqlite|md|mdx|rb|txt|sh|service|plist|desktop|svg|png|"
    "ico|icns|conf|ini|lock|sock|pid|tar|gz|zip|dmg|deb|rpm|exe|app|html|css|js|mjs|ts|tsx|"
    "rs|env|cfg|example|internal|local|test|dev|com|io|ai|org|net|key|pem|crt|xml|vsix|zsh|"
    "bash|fish|ps1|bat|cmd|spec|svc|socket|err|out|tmp|bak|whl"
)

IDENT = r"[A-Za-z0-9_]"


def _prev(s: str, i: int) -> str:
    """Character before index i, treating a backslash escape such as \\n as a boundary."""
    if i <= 0:
        return ""
    if i >= 2 and s[i - 2] == "\\" and s[i - 1].isalpha():
        return " "
    return s[i - 1]


def _package_entries() -> frozenset[str]:
    names: set[str] = set()
    for root in (REPO / OG, REPO / "zof_neutral"):
        if root.is_dir():
            names.update(p.name for p in root.iterdir())
            names.update(p.stem for p in root.iterdir())
    return frozenset(names)


_PACKAGE_ENTRIES = _package_entries()


def _is_package_path(rest: str) -> bool:
    """False for a namespaced id such as a managed model (``zof-neutral/claude-sonnet-4-6``)."""
    whole = re.match(r"[^\"'`\s]*", rest)
    text = (whole.group(0) if whole else "").rstrip(".,;)")
    first = text.split("/", 1)[0]
    return (
        not first
        or first in _PACKAGE_ENTRIES
        or any(c in text for c in "_*<:{")
        or text.endswith((".py", ".pyi", "/"))
    )


def _in_string_or_comment(s: str, start: int) -> bool:
    line = s[s.rfind("\n", 0, start) + 1 : start]
    line = re.sub(r"\\.", "", line)
    if "#" in line or "//" in line:
        return True
    return any(line.count(q) % 2 for q in ('"', "'", "`"))


def _is_code_identifier(s: str, start: int, end: int) -> bool:
    if s[start - 1 : start] == "{" and s[end : end + 1] in ("}", "!", ":"):
        return True  # an f-string or template placeholder
    if _in_string_or_comment(s, start):
        return False
    head = s[max(0, start - 8) : start]
    tail = s[end : end + 8]
    return bool(
        re.search(r"(?:const|let|var|if|else|not|and|or|in|return|await|for|yield)\s+$", head)
        or re.search(r"(?<!\\)[\[(,{]\s*$", head)
        or re.match(
            r"\s*(?:\??(?::(?![/\\])|[,)\]}])|=(?![=>])|\s(?:if|else|for|in|and|or)\b)", tail
        )
    )


# ``<repo or package root> / "name"`` in Python is the package directory, not the CLI binary.
_PKG_DIR_LEFT = re.compile(
    r"(?:root\(\)|ROOT|\broot|REPO\w*|parents\[\d\]|parent\.parent|site_packages|repo_like"
    r"|workspace|candidate|shadow_dir|(?:package\w*|pkg\w*|decoy|conflicting)\s*=\s*[\w.()]+)"
    r"\s*/\s*[\"']$"
)


def _lower_form(s: str, start: int, end: int, suffix: str, path_mode: bool, lang: str = "") -> str:
    """Pick zof_neutral / zof-neutral / zofNeutral for a lowercase old name from its neighbours."""
    before = _prev(s, start)
    after = s[end : end + 1]
    snake = "zof_neutral" + (f"_{suffix}" if suffix else "")
    kebab = "zof-neutral" + (f"-{suffix}" if suffix else "")
    camel = "zofNeutral" + suffix.capitalize()
    # A JS object key mapping to a string is a value key (Record<"zof-neutral" | ...>): quote it.
    line_head = s[s.rfind("\n", 0, start) + 1 : start]
    if lang == "js" and not line_head.strip() and re.match(r":\s*[\"'`]", s[end:]):
        return f'"{kebab}"'
    # A bare name used as a variable in code is an identifier, not the CLI name.
    if (
        lang
        and before not in "_-"
        and after not in "_-"
        and not after.isupper()
        and _is_code_identifier(s, start, end)
    ):
        return snake if lang == "py" else camel
    if after.isupper():
        return camel
    if after == "_" or before == "_":
        return snake
    if after == "-" or before == "-":
        return kebab
    head = s[max(0, start - 16) : start]
    if re.search(r"(?:import|from|-m)\s+$|-m[\"'],\s*[\"']$", head):
        return snake
    # Module names in Python: loggers, sys.modules keys, importlib lookups, path segments.
    if (
        lang == "py"
        and before
        and before in "\"'"
        and (
            re.search(
                r"(?:getLogger\(|modules\[|import_module\(|find_spec\(|path\.join\()[\"']$", head
            )
            or re.search(_PKG_DIR_LEFT, s[max(0, start - 60) : start])
            or re.match(r"[\"']\s*/", s[end:])
        )
    ):
        return snake
    if re.match(r"\\?\.api\b", s[end:]):
        return snake  # the protobuf package, zof_neutral.api.*
    escaped_dot = s[end : end + 2] == "\\."
    if escaped_dot:
        after = "."  # an escaped dot in a regex: a module or package path
        end += 1
    prior_is_ident = bool(re.match(r"[A-Za-z0-9_)\]]", _prev(s, start - 1) or " "))
    if (
        lang == "js"
        and not escaped_dot
        and (after == "." or (before == "." and prior_is_ident))
        and not _in_string_or_comment(s, start)
    ):
        return camel
    if before == ".":
        prior = _prev(s, start - 1)
        if prior and re.match(r"[A-Za-z0-9_)\]]", prior):
            return snake
        return kebab
    if after == ".":
        m = re.match(r"\.([A-Za-z_]+)", s[end:])
        ext = m.group(1) if m else ""
        if ext in ("py", "pyi", "pyc", "pth"):
            return snake
        if lang == "py" and s[end + 1 : end + 2] in ("'", '"'):
            return snake  # a module prefix such as "zof_neutral."
        if not ext and (s[end + 1 : end + 2] == "{" or (lang and s[end + 1 : end + 2] == "<")):
            return snake  # a dotted key or module path built from a placeholder
        # Subpackages whose names look like file extensions (zof_neutral.db, zof_neutral.spec).
        if ext in ("db", "spec") and before != "/":
            return snake
        if not ext or re.fullmatch(_KEBAB_EXTS, ext):
            return kebab
        return snake
    if after == "/" and before and before in "\"'" and not _is_package_path(s[end + 1 :]):
        return kebab  # a namespaced id such as a managed model, not a package path
    if after == "/" and re.match(r"/(?:c|v1|auth|settings)/", s[end:]):
        return kebab  # a URL base path such as /zof-neutral/c/<id>
    if after in ("/", "*"):
        return snake
    if path_mode and not after:
        return snake
    if after.isdigit():
        return snake
    return kebab


def _cap_form(s: str, start: int, end: int, path_mode: bool, ident_file: bool) -> str:
    before = _prev(s, start)
    after = s[end : end + 1]
    # HTTP header style (X-Zof-Neutral-Session-Id), not prose such as "Zof Neutral-owned".
    if not path_mode and (before == "-" or re.match(r"-(?![a-z])", s[end:])):
        return "Zof-Neutral"
    if path_mode or ident_file or before == "@":
        return "ZofNeutral"
    if (before and re.match(IDENT, before)) or (after and re.match(IDENT, after)):
        return "ZofNeutral"
    if re.search(r"(?:class |import |struct |enum |interface |type |@style/|\.)$", s[:start]):
        return "ZofNeutral"
    if s[:start].endswith("/") and not after.isspace():
        return "ZofNeutral"  # a path segment; "/<Name> is ..." in a regex stays prose
    if (after == "/" and not before.isspace()) or re.match(r"\.(?!app\b)[A-Za-z]", s[end:]):
        return "ZofNeutral"
    return "Zof Neutral"


_COMPOUND_SUFFIXES = ("dev", "agents")


def _sub_lower_old(s: str, path_mode: bool, lang: str) -> str:
    def repl(m: re.Match[str]) -> str:
        return _lower_form(s, m.start(), m.end(), "", path_mode, lang)

    return re.sub(rf"{OG}s?", repl, s)


def _sub_cap_old(s: str, path_mode: bool, ident_file: bool) -> str:
    def repl(m: re.Match[str]) -> str:
        return _cap_form(s, m.start(), m.end(), path_mode, ident_file)

    return re.sub(rf"{CAP}s?", repl, s)


def _sub_omni(s: str, path_mode: bool, ident_file: bool, lang: str) -> str:
    s = re.sub(rf"{_O.upper()}(?=[A-Z])", "ZOF_NEUTRAL_", s)
    s = re.sub(rf"{_O.upper()}(?![a-z])", "ZOF_NEUTRAL", s)

    def cap(m: re.Match[str]) -> str:
        suffix = m.group(1) or ""
        before = _prev(s, m.start())
        after = s[m.end() : m.end() + 1]
        if (
            path_mode
            or ident_file
            or suffix
            or (before and re.match(IDENT, before))
            or (after and re.match(IDENT, after))
        ):
            return "ZofNeutral" + suffix.capitalize()
        return "Zof Neutral"

    s = re.sub(rf"{_O.capitalize()}({'|'.join(_COMPOUND_SUFFIXES)})?(?![a-z])", cap, s)

    def low(m: re.Match[str]) -> str:
        return _lower_form(s, m.start(), m.end(), m.group(1) or "", path_mode, lang)

    return re.sub(rf"{_O}({'|'.join(_COMPOUND_SUFFIXES)})?(?![a-z])", low, s)


# Ordered literal rewrites that the generic case rules would get wrong.
_UPSTREAM = f"{OG}-ai/{OG}"
# In docs, links to upstream PRs and issues lose their URL: those numbers are not ours.
DOC_ONLY: list[tuple[str, str]] = [
    (
        rf"\[([^\]\n]*)\]\(https?://github\.com/{_UPSTREAM}/(?:pull|issues)/\d+[^)\s]*\)",
        r"\1",
    ),
    (rf"https?://github\.com/{_UPSTREAM}/(?:pull|issues)/(\d+)(?:#[\w-]+)?", r"upstream #\1"),
]
_DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt")

SPECIFIC: list[tuple[str, str | Callable[[re.Match[str]], str]]] = [
    # "an <old name>" reads "a Zof Neutral".
    (rf"\b([Aa])n (?=[`\"'*]*(?:{OG}|{CAP}|{UP}))", r"\1 "),
    # Composite actions pinned to the upstream repo become local actions.
    (rf"(?m)uses: *{_UPSTREAM}/(\.github/actions/[\w-]+)@\S+(?:[ \t]*#.*)?$", r"uses: ./\1"),
    (rf"(github\.com[/:]){_UPSTREAM}", r"\1Zof-AI/zof-neutral"),
    (rf"(github\.com[/:]){OG}-ai/", r"\1Zof-AI/"),
    (rf"(ghcr\.io/){_UPSTREAM}", r"\1zof-ai/zof-neutral"),  # image names are lowercase
    (rf"{_UPSTREAM}", "Zof-AI/zof-neutral"),
    (rf"{OG}-ai", "zof-ai"),
    (
        rf"https?://(?:www\.)?{OG}\.ai(?:/[^\s)\]\"'`>,]*)?",
        "https://github.com/Zof-AI/zof-neutral#readme",
    ),
    (rf"@{OG}\.ai\b", "@zofai.com"),
    (rf"\b{OG}\.ai\b", "neutral.zof.ai"),
    (rf"ai\\\.{OG}\\\.desktop-dev", r"ai\\.zof\\.neutral-dev"),  # inside a regex
    (rf"ai\.{OG}\.desktop-dev", "ai.zof.neutral-dev"),
    (rf"ai\.{OG}\.desktop", "ai.zof.neutral"),
    (rf"ai\.{OG}\b", "ai.zof.neutral"),
    (rf"ai/{OG}/", "ai/zof/neutral/"),
    (rf"/home/{OG}\b", "/home/zof-neutral"),
    (rf"([\"'])\*{OG}\*", r"\1*zof*neutral*"),  # file globs match ai.zof.neutral and zof-neutral
    (rf"\b{OG}\.gitprovider\b", "zof-neutral.gitprovider"),  # git config sections take no "_"
    # The spaces SDK global: window.zofNeutral everywhere, in code and in docs.
    (rf"\bwindow\.{OG}\b", "window.zofNeutral"),
    (rf"defineProperty\(window, (['\"]){OG}\1", r"defineProperty(window, \1zofNeutral\1"),
    (rf"\b{OG}\.{OG}\.svc\b", "zof-neutral.zof-neutral.svc"),  # Kubernetes service DNS
    # The desktop app's data dirs are named after its product name, "Zof Neutral".
    (
        rf"(Application Support|Caches|Logs|\.config|\.cache|\.local/state|APPDATA%|Roaming)"
        rf"/{CAP}\b",
        r"\1/Zof Neutral",
    ),
    (rf"(\}}|%)/{CAP}(?=[\"'\s/]|$)", r"\1/Zof Neutral"),
    (rf"@{OG}/", "@zof-neutral/"),  # npm scope
    # uv.lock conflict markers carry the package name's length.
    (rf"\b(extra|group)-{len(OG)}-{OG}-", r"\1-11-zof-neutral-"),
    # MCP server name: tool prefixes and permission rules use the kebab name.
    (rf"mcp__{OG}(?![A-Za-z0-9])", "mcp__zof-neutral"),
    (rf"(?i)(mcp\(){OG}(?=[/:])", r"\1zof-neutral"),
    (rf"(mcp_servers|mcpServers|servers)\.{OG}\b", r"\1.zof-neutral"),
    (rf"/simple/{OG}/", "/simple/zof-neutral/"),  # PEP 503 project URL
    (rf'known-first-party = \["{OG}"\]', 'known-first-party = ["zof_neutral"]'),
    (rf"{UP}S?", "ZOF_NEUTRAL"),
]

_LANGS = {".py": "py", ".ts": "js", ".tsx": "js", ".js": "js", ".mjs": "js", ".cjs": "js"}
_IDENT_FILE_SUFFIXES = (".pbxproj", ".xcscheme", ".xcworkspacedata", ".entitlements", ".xcconfig")


def _is_workspace_mount(s: str, m: re.Match[str]) -> bool:
    """Not a database name in a ``user@host/db`` URL, nor the Slack slash command."""
    before = s[max(0, m.start() - 80) : m.start()]
    if re.search(r"@[\w.\[\]:-]*$", before) or re.search(r":(?:5432|26257|3306)$", before):
        return False
    return not re.match(r"`? (?:setup|command|logout|config)\b", s[m.end() : m.end() + 12])


def rewrite(text: str, rel: str = "", path_mode: bool = False) -> str:
    """Rewrite every old-name form in text; kept names come back unchanged."""
    kept: list[str] = []

    def stash(m: re.Match[str]) -> str:
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"

    s = _KEEP_RE.sub(stash, text)
    mount_re = _SLACK_MOUNT_RE if rel.startswith("packages/slack/") else _MOUNT_RE
    s = mount_re.sub(lambda m: stash(m) if _is_workspace_mount(s, m) else m.group(0), s)
    if not path_mode:
        if rel.endswith(_DOC_SUFFIXES):
            for pattern, repl in DOC_ONLY:
                s = re.sub(pattern, repl, s)
        for pattern, repl in SPECIFIC:
            s = re.sub(pattern, repl, s)
    else:
        s = re.sub(rf"{UP}S?", "ZOF_NEUTRAL", s)
    ident_file = rel.endswith(_IDENT_FILE_SUFFIXES)
    lang = "" if path_mode else _LANGS.get(Path(rel).suffix, "")
    s = _sub_cap_old(s, path_mode, ident_file)
    s = _sub_lower_old(s, path_mode, lang)
    s = _sub_omni(s, path_mode, ident_file, lang)
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], s)


def new_path(rel: str) -> str:
    parts = rel.split("/")
    out: list[str] = []
    for i, part in enumerate(parts):
        if part == "ai" and i + 1 < len(parts) and parts[i + 1].lower() == OG:
            out.append(part)
            continue
        if i > 0 and parts[i - 1] == "ai" and part == OG:
            out.extend(["zof", "neutral"])
            continue
        out.append(rewrite(part, rel, path_mode=True))
    return "/".join(out)


_ANY_OLD = re.compile(rf"(?i:{OG}|{_O})")


def tracked_files() -> list[str]:
    res = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, check=True, capture_output=True
    ).stdout.decode()
    return [f for f in res.split("\0") if f]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="report changes without writing")
    args = ap.parse_args()

    files = tracked_files()
    content_changes = 0
    for rel in files:
        if rel in SKIP_FILES:
            continue
        p = REPO / rel
        if p.is_symlink() or not p.is_file():
            continue
        raw = p.read_bytes()
        if b"\0" in raw[:8000]:  # git's binary heuristic
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if not _ANY_OLD.search(text):
            continue
        new = (
            _rewrite_migration_imports(text) if _MIGRATIONS_DIR.match(rel) else rewrite(text, rel)
        )
        if new != text:
            content_changes += 1
            if not args.dry_run:
                p.write_bytes(new.encode("utf-8"))

    moves = {rel: new_path(rel) for rel in files if rel not in SKIP_FILES and _ANY_OLD.search(rel)}
    moves = {a: b for a, b in moves.items() if a != b}
    targets: dict[str, str] = {}
    for a, b in moves.items():
        if b in targets or (b not in moves and (REPO / b).exists() and b.lower() != a.lower()):
            print(f"collision: {a} -> {b}", file=sys.stderr)
            return 1
        targets[b] = a
    for a, b in sorted(moves.items()):
        if args.dry_run:
            continue
        (REPO / b).parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "mv", "-k", a, b], cwd=REPO, check=True)
    print(
        f"{'would rewrite' if args.dry_run else 'rewrote'} {content_changes} files, "
        f"{'would move' if args.dry_run else 'moved'} {len(moves)} paths"
    )
    if args.dry_run:
        for a, b in sorted(moves.items()):
            print(f"  {a} -> {b}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
