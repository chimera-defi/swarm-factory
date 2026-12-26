"""Added Python imports or module-level helpers not referenced in the diff's new code."""
import re

NAME = "unused_python"
KINDS = ("build", "review")
MEASURE = "should reduce merges that leave unused imports or dead module-level helpers"
IMPORT = re.compile(r"^\s*import\s+(.+)$")
FROM = re.compile(r"^\s*from\s+(\S+)\s+import\s+(.+)$")
DEF = re.compile(r"^(?:async\s+)?def\s+(\w+)\s*\(")
IDENT = re.compile(r"\b[A-Za-z_]\w*\b")


def _names(line):
    m = IMPORT.match(line)
    if m:
        out = []
        for part in m[1].split(","):
            bits = part.strip().split()
            if not bits or bits[0] == "*": continue
            out.append(bits[-1] if len(bits) == 3 and bits[1] == "as" else bits[0].split(".")[0])
        return out
    m = FROM.match(line)
    if m and m[1] != "__future__" and "(" not in m[2]:
        out = []
        for part in m[2].split(","):
            bits = part.strip().split()
            if not bits or bits[0] == "*": continue
            out.append(bits[-1] if len(bits) == 3 and bits[1] == "as" else bits[0])
        return out
    return []


def _scan(added, removed, post, findings):
    for line in added:
        for n in _names(line):
            if not any(n in IDENT.findall(p) and p.strip() != line.strip() for p in post):
                findings.append(f"unused added import {n}")
        m = DEF.match(line)
        if m:
            n = m[1]
            if not any(n in IDENT.findall(p) and p.strip() != line.strip() for p in post):
                findings.append(f"unused added helper {n}")
    for line in post:
        for n in _names(line) + ([m[1]] if (m := DEF.match(line)) else []):
            if any(n in IDENT.findall(r) for r in removed):
                if not any(n in IDENT.findall(p) for p in post if p.strip() != line.strip()):
                    findings.append(f"unused {n} after diff")


def check(diff, final_text):
    findings, added, removed, post = [], [], [], []
    file = ""
    for line in (diff or "").splitlines():
        if line.startswith("+++ "):
            if file.endswith(".py"):
                _scan(added, removed, post, findings)
            file = line[4:].split("\t", 1)[0].strip()
            added, removed, post = [], [], []
            continue
        if not file.endswith(".py") or line.startswith(("---", "@@")):
            continue
        if line.startswith("+"):
            added.append(line[1:]); post.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith(" "):
            post.append(line[1:])
    if file.endswith(".py"):
        _scan(added, removed, post, findings)
    return "; ".join(dict.fromkeys(findings)) or None
