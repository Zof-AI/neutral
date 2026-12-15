"""Every zof_neutral.x.y named in text must be a module, a name in one, or a known label."""
import ast, pathlib, re, subprocess
PKG = pathlib.Path("packages/neutral/src/zof_neutral")
import sys; sys.path.insert(0, "packages/neutral/src")
from zof_neutral._moved_modules import MOVED_MODULES
tops = {v.removeprefix("zof_neutral.") for v in MOVED_MODULES.values()}
labels = set(pathlib.Path("scripts/restructure/stored_labels.txt").read_text().split())
cache = {}
def names(f):
    if f not in cache:
        t = f.read_text(); cache[f] = set(re.findall(r"\w+", t)) 
    return cache[f]
bad = set()
for rel in subprocess.run(["git", "ls-files", "-z"], capture_output=True, text=True).stdout.split("\0"):
    p = pathlib.Path(rel)
    if not rel or rel.startswith("scripts/restructure") or "test_restructure" in rel or p.is_symlink() or not p.is_file(): continue
    try: text = p.read_text()
    except Exception: continue
    for m in re.finditer(r"(?<![\w.-])zof_neutral((?:\.\w+)+)", text):
        parts = m.group(1)[1:].split(".")
        if m.group(0) in labels or not any(m.group(1)[1:] == t or m.group(1)[1:].startswith(t + ".") for t in tops): continue
        i = 0; cur = PKG
        while i < len(parts) and (cur / parts[i]).is_dir(): cur /= parts[i]; i += 1
        f = cur / "__init__.py"
        if i < len(parts) and (cur / f"{parts[i]}.py").is_file(): f = cur / f"{parts[i]}.py"; i += 1
        if i < len(parts) and (not f.is_file() or parts[i] not in names(f)): bad.add((rel, text.count("\n", 0, m.start()) + 1, m.group(0)))
    for m in re.finditer(r"packages/neutral/src/(zof_neutral/[\w/]+\.py)\b", text):
        if not (pathlib.Path("packages/neutral/src") / m.group(1)).exists(): bad.add((rel, text.count("\n", 0, m.start()) + 1, m.group(0)))
for b in sorted(bad): print("TOKEN", *b)
print("TOKENS-BAD", len(bad))
