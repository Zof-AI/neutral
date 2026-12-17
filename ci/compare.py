"""Compare two sets of junit files by test, ignoring where the tests folder sits."""
import pathlib, re, sys, xml.etree.ElementTree as ET

KIND = sys.argv[1] if len(sys.argv) > 1 else "suite"

def load(side):
    out = {}
    for f in sorted(pathlib.Path("results").glob(f"{KIND}-{side}-*/junit.xml")):
        for c in ET.parse(f).getroot().iter("testcase"):
            name = re.sub(r"^(packages\.neutral\.|apps/web/|web/)", "", c.get("classname") or "") + "::" + re.sub(r"^packages\.neutral\.", "", c.get("name") or "")
            kinds = {e.tag for e in c}
            msg = next(((e.get("message") or "")[:300] for e in c if e.tag in ("failure", "error")), "")
            out[name] = ("fail" if kinds & {"failure", "error"} else "skip" if "skipped" in kinds else "pass", msg)
    return out

before, after = load("before"), load("after")
for side, d in (("before", before), ("after", after)):
    n = {k: sum(v[0] == k for v in d.values()) for k in ("pass", "fail", "skip")}
    print("TOTAL", side, len(d), n, "files", len(list(pathlib.Path("results").glob(f"{KIND}-{side}-*/junit.xml"))))
gone = sorted(before.keys() - after.keys()); new = sorted(after.keys() - before.keys())
print("ONLY-BEFORE", len(gone)); print("\n".join(f"  - {x}" for x in gone[:80]))
print("ONLY-AFTER", len(new)); print("\n".join(f"  + {x} {after[x][0]}" for x in new[:80]))
worse = [k for k in before.keys() & after.keys() if before[k][0] != after[k][0]]
print("CHANGED", len(worse))
for k in sorted(worse): print(f"  {before[k][0]} -> {after[k][0]} {k} :: {after[k][1] or before[k][1]}".replace("\n", " "))
print("FAIL-BOTH", sum(before[k][0] == after[k][0] == "fail" for k in before.keys() & after.keys()))
sys.exit(any(after[k][0] == "fail" for k in after if before.get(k, ("",))[0] != "fail"))
