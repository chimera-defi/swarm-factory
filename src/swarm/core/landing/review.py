"""Review verdict parsing."""
from __future__ import annotations

import re

from swarm.core import settings, telemetry_parse as _log

LAND = "land"
FIX = "fix"
DROP = "drop"
UNREADABLE = "unreadable"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_HEAD = re.compile(r"(?i)^[\s*_`#>-]*(?:(?:final|review|overall)\s+)?VERDICT\b")
_BARE = re.compile(r"(?i)^[\s*_`#>]*(land|fix first|fix|do not land)[.*_`\s]*$")
_TAIL = re.compile(r"""(?i)^[^"'()=/\\]*\bverdict\s*:[\s*]*(land|fix|drop)[\s*.]*$""")
_NEG = re.compile(r"(?i)(?:\bdo\s+not|\bdon'?t|\bnever|\bmust\s+not|\bmustn'?t|\bshould\s+not|\bshouldn'?t|\bwould\s+not|\bwouldn'?t|\bwill\s+not|\bwon'?t|\bcannot|\bcan'?t|\bnot|\bno|\bwithout|\bunsafe|\b\w+n['\u2019]t)\s+(?:[\w'-]+\s+){0,3}$")
_FIXFIRST = re.compile(r"(?i)^\W*(?:fix(?!e[sd]\b)|needs?\b|blocked\b|(?:request\s+)?changes\b|reject|hold\b|rework\b|revise\b|not\s+ready\b|(?:ok(?:ay)?\s+to\s+)?land\s+(?:only\s+(?:after|once|if|when)|once|if|when|unless|until|after\s+(?:(?:a|the|this|these)\s+)?(?:fix(?:es)?|changes|rework)\b(?!.*\bfixed\s+(?:in|here|on|by)\b))\b)")
_CHANGES = re.compile(r"(?i)(?<!\bno\s)(?<!\bnot\s)\bchanges\s+requested\b|(?<!\bno\s)(?<!\bnot\s)\brequested\s+changes\b|(?<!\bno\s)(?<!\bnot\s)\brequest(?:ed|s)?\s+changes?\b|\bneeds?\s+(?:fix|work|changes?)\b")
_TEMPLATE = re.compile(r"(?i)\b(?:land|drop|fix)(?:\s*[|/]\s*(?:land|drop|fix(?: first)?)\b)+")
_ABSENT_EP = re.compile(r"""(?is)(?:endpoint|commit|revision|sha|object)\b[^\n]{0,60}?\b(?:does\s+not\s+exist|doesn'?t\s+exist|not\s+exist|not\s+found|unknown\s+revision|bad\s+revision|no\s+such|not\s+in\s+(?:this|the)\s+(?:repo|repository|worktree|checkout|snapshot)|(?:can\s*not|cannot|could\s+not)\s+be\s+(?:read|resolved|found))\b|\bfatal:\s*(?:bad\s+revision|unknown\s+revision|ambiguous\s+argument|needed\s+a\s+single\s+revision|no\s+merge\s+base)|\b(?:does\s+not\s+exist|doesn'?t\s+exist|not\s+found|unknown\s+revision|bad\s+revision|no\s+such\s+(?:commit|object|revision|ref)|not\s+in\s+(?:this|the)\s+(?:repo|repository|worktree|snapshot))\b[^\n]{0,60}?\b(?:endpoint|commit|revision|sha|object)\b""")
_GONE_TIP = re.compile(r"""(?i)\b(?:tip|target|endpoint|commit(?:\s+range)?|range)\b[\s*`'"]*(?:[0-9a-f]{7,40})?[\s*`'"]*(?:is\s+|are\s+)?(?:absent|not\s+present|not\s+an\s+object|not\s+in\s+(?:this|the)\s+(?:repo(?:sitory)?|worktree|checkout|snapshot))\b""")
_BRANCH_GONE = re.compile(r"""(?i)(?:\b(?:branch|ref)\b[^\n]{0,80}?\blane/[A-Za-z0-9_./-]+\b|\blane/[A-Za-z0-9_./-]+\b|\bbranch\s+[A-Za-z0-9_./-]+\b)[^\n]{0,60}?\b(?:is\s+)?(?:missing\s+(?:from|in|at)\s+(?:this|the)\b|missing\s*[.;:,]?\s*$|absent\s+(?:from|in|at)\s+(?:this|the)\b|not\s+present\s+(?:in|from)\s+(?:this|the)\b|not\s+in\s+(?:this|the)\s+(?:repo(?:sitory)?|worktree|checkout|snapshot)\b|does\s+not\s+exist\b|no\s+such\s+branch\b)|\bunknown\s+revision\b[^\n]{0,60}?\blane/[A-Za-z0-9_./-]+\b|\blane/[A-Za-z0-9_./-]+\b[^\n]{0,60}?\bunknown\s+revision\b""")
_EP_NAMED = re.compile(r"""(?i)\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|\b(?:endpoint|commit|revision|sha|object)\s+[0-9a-f]{7,40}\b|\breviewed\s+commits?\b|\bfatal:""")


def _trim(text: str) -> str:
    return (text or "").strip("*_`~'\"[](){},.;:!? \t")


def _own_words():
    """(words, line pattern) of landing.verdict_words, the installation's own verdicts; the pattern is None without any."""
    words = [str(w).lower() for w in settings.get("landing.verdict_words")]
    return words, re.compile(rf"(?i)^[\s*_`#>]*(verdict\W+)?((?:not\s+)?(?:{'|'.join(map(re.escape, words))}))\b") if words else None


def _absent_ep(text: str) -> bool:
    """The text says a reviewed commit is missing; it must name one ('object not found in the cache' is a finding)."""
    if re.search(r"(?i)\balready\b|\bsupersed|\bidentical\b", text): return False
    if _GONE_TIP.search(text) or _BRANCH_GONE.search(text): return True
    return bool(_ABSENT_EP.search(text) and _EP_NAMED.search(text))


def absent_drop(text) -> bool:
    """True when a VERDICT: drop line says the reviewed branch/commit is absent from that checkout (bare drops via their neighbour lines, as in review_outcome)."""
    lines = _ANSI.sub("", _log.oc2_plain(text or "")).splitlines()
    for i, line in enumerate(lines):
        if not (_HEAD.match(line) or _TAIL.match(line) or _BARE.match(line)): continue
        if not re.search(r"(?i)\bdrop\b", line): continue
        cand = [line]
        nxt = next((l for l in lines[i + 1:] if l.strip()), "")
        if nxt and not (_HEAD.match(nxt) or _TAIL.match(nxt) or _BARE.match(nxt)): cand.append(nxt)
        if re.fullmatch(r"(?i)\W*(?:verdict)?\W*drop\W*", line):
            prev = next((l for l in reversed(lines[:i]) if l.strip()), "")
            if prev: cand.append(prev)
        if any(_absent_ep(c) for c in cand): return True
    return False


def review_outcome(text):
    """(land|fix|drop|None, deciding line) of a review log; a negated 'do not land' is drop, and templates/absent-tip drops are no verdict."""
    text = _log.worker_text(text)
    val, hit = None, ""
    lines = _ANSI.sub("", text or "").splitlines()
    words, own_line = _own_words()
    for i, line in enumerate(lines):
        if hit and not hit.startswith(">") and line.lstrip().startswith(">"): continue   # a quoted verdict never overrides the reviewer's own
        bare = _BARE.match(line)
        if bare:
            word = bare.group(1).lower()
            val = LAND if word == "land" else FIX if word.startswith("fix") else DROP
            hit = line.strip()
            continue
        if own := own_line and own_line.match(line):   # after a verdict line, an own word is prose unless it says "verdict"; "not WORD" takes back a yes
            word = own.group(2).strip()
            if val is None or own.group(1) or (word.lower().startswith("not") and val.lower() in (LAND, *words)): val, hit = word, line.strip()
            continue
        if not (_HEAD.match(line) or _TAIL.match(line)): continue
        body = line.split(":", 1)[1] if ":" in line else re.sub(r"(?i)^.*?\bVERDICT\b\W*", "", line)
        body = _trim(body)
        if not body:
            for nxt in lines[i + 1:]:
                if nxt.strip():
                    body = _trim(nxt); break
        if _FIXFIRST.match(body) or _CHANGES.search(body):
            val, hit = FIX, line.strip(); continue
        body = _TEMPLATE.sub("", body, count=1).strip()
        got = None
        for word in re.finditer(r"(?i)\b(land|drop)\b", body):
            neg = bool(_NEG.search(body[:word.start()]))
            got = (DROP if word.group(1).lower() == "land" else LAND) if neg else word.group(1).lower()
            break
        if got == DROP:
            absent = _absent_ep(body or line)
            if not absent:
                nxt = next((l for l in lines[i + 1:] if l.strip()), "")
                if nxt and not (_HEAD.match(nxt) or _TAIL.match(nxt) or _BARE.match(nxt)): absent = _absent_ep(nxt)
            if not absent and re.fullmatch(r"(?i)\W*(?:verdict)?\W*drop\W*", line):
                absent = _absent_ep(next((l for l in reversed(lines[:i]) if l.strip()), ""))
            if absent:
                if val == LAND: val, hit = None, ""
                continue
        if got: val, hit = got, line.strip()
    return val, hit


def parse_verdict(text) -> str:
    """Return the last verdict in review text: land, fix, drop, a word of landing.verdict_words or its "not", or unreadable."""
    val, _ = review_outcome(text)
    return val or UNREADABLE
