"""Canonical brief parser and checker (stdlib only).

A brief is a short header of `key: value` lines with known keys, then free task
text. This is the same header the `swarm` CLI and the runner read (one key list,
`routing.HEADER_KEYS`, `timeout:` included), and the same
reasons and wording `swarm.problems`/`brief_reason` report, so a brief accepted
here is accepted there.

`parse` returns the structured `Brief`; `render` turns it back into text;
`problems` lists why a brief would not run; `repair` applies the mechanical fixes
it can (BOM and CRLF, header order, a relative cwd, a missing lane) and says what
it changed. It never touches the filesystem except to test a cwd when asked.
Named reasons, fixes, causes and the removed-worktree repair also live here.
"""
from __future__ import annotations
import logging

import os
import pathlib
import re
import subprocess
import threading
from dataclasses import dataclass, field
from swarm.core import config as _config
from swarm.core import settings

# One header-key list (routing.HEADER_KEYS, which is core.config's). `timeout:` is honoured by the
# runner, so it must be recognised here too.
KEYS = _config.HEADER_KEYS
MAX_BRIEF = 64 * 1024
PRIV_REPORT = _config.site_path("priv_reports")
PRIV_REPORT_REL = re.compile(rf"(?<![\w./-])(?:\./)?{re.escape(PRIV_REPORT.name)}/([^\s\"'`]+)" if PRIV_REPORT else r"$^")
SESSION_RE = re.compile(r"[a-z0-9][a-z0-9-]*")

# Named reasons and the exact wording `brief_reason` uses.
FRONTMATTER_NOT_CLOSED = "frontmatter not closed"
NO_CWD = "no cwd: header"
FEWER_LINES = "fewer than 3 lines"
EMPTY_TASK = "empty task"
FIRST_LINE = "first line must be cwd"
SECOND_LINE = "second line must be lane"
CWD_NOT_DIR = "cwd is not a directory"
BAD_SESSION = "bad session"

# Optional host hooks set by the flat compatibility facade (core stays stdlib-only).
PRIVACY_HIT = None       # callable(text) -> bool
CONF_LOADER = None       # callable() -> routing config dict
REPO_CANDIDATES = None   # callable(conf) -> iterable of existing repo roots

HEADER_RE = re.compile(r"(\w+):[ \t]*(.*)")

# Fixes keyed by the stable name at the start of a reason.
FIXES = {
    FRONTMATTER_NOT_CLOSED: "close the --- frontmatter or drop it: line 1 cwd: /absolute/dir, line 2 lane: any|NAME",
    NO_CWD: "line 1 must be cwd: /an/absolute/dir that exists (or a 'Repo <path>' line under frontmatter)",
    FIRST_LINE: "line 1 must be cwd: /an/absolute/dir",
    SECOND_LINE: "line 2 must be lane: any|NAME",
    FEWER_LINES: "write cwd:, lane: and the task (3 lines minimum)",
    CWD_NOT_DIR: "point cwd: at a directory that exists",
    EMPTY_TASK: "write the task: what to change and the check to run",
    BAD_SESSION: "use a session name: [a-z0-9][a-z0-9-]*",
    "brief too large": "shorten it: repeated context goes to a file referenced by path, or pin a lane with a bigger brief_max",
    "unknown lane": "use lane: any or a lane that exists",
    "missing output": "name the output with paths: or collect:",
    "no check": "name the one narrow check to run and the file it must produce",
    "bad id": "use an id matching [A-Za-z0-9][A-Za-z0-9._-]* with no '--'",
    "duplicate": "use a new id; the queue, taken and done folders already hold this id",
    "review id ": "rename the review id or review that job in its repo",
}
# Cause classes for telemetry.classify, matched by the start of the named reason.
CAUSES = (
    (NO_CWD, "cwd_missing"), (CWD_NOT_DIR, "cwd_missing"),
    (FIRST_LINE, "bad_format"), (SECOND_LINE, "bad_format"), ("frontmatter", "bad_format"),
    (FEWER_LINES, "bad_format"), (BAD_SESSION, "bad_format"), (EMPTY_TASK, "empty_task"),
    ("brief too large", "brief_too_large"), ("unknown lane", "vague_pin"), ("lane ", "vague_pin"),
    ("unreadable host path", "unreadable_host_path"),
    ("missing output", "missing_output"), ("no check", "no_check"),
    ("bad id", "bad_id"), ("duplicate", "duplicate"), ("review id ", "review_id_collision"),
)
_LEGACY = (("not enough values to unpack", FEWER_LINES),
           ("frontmatter has no closing", FRONTMATTER_NOT_CLOSED),
           ("frontmatter brief has no cwd", NO_CWD))

@dataclass
class Brief:
    """A parsed brief: recognised headers, the task text, and the original."""
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""
    raw: str = ""

# "never touch a.tsv, b.db", "change no code and no live state (x.tsv)": up to the sentence end or a turn back to work
FORBIDDEN = re.compile(r"(?i)(?:\b(?<!reference only \()(?:never|do not|don'?t)\s+(?:hand-)?(?:touch|write|change|edit|modify|open|install)\b\s*:?|\bno\s+search(?:ing)?\s+(?:across|under)\b|\b(?:change|touch|write|edit|modify)\s+no\b)"
                       r"(?:(?!\.(?:\s|$)|[;]|\b(?:but|then|instead|only)\b|[,:]\s*(?:just\s+)?(?:add|change|check|count|create|edit|fix|inspect|modify|patch|read|run|write)\b).)*")

_BRANCH = re.compile(r"(?:(?<=\.\.)|(?<![A-Za-z0-9_./-]))(?:refs/heads/)?(lane/[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)*)")


def named_branches(text):
    """Local lane names in prose, ranges or fully qualified branch refs."""
    return list(dict.fromkeys(_BRANCH.findall(text or "")))


def allowed_text(text):
    """Brief text without what it forbids: a file named only there is neither needed nor written by the job."""
    return FORBIDDEN.sub(" ", text or "")

FILE_TOKEN = re.compile(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+(?![\w/])")   # "~/.local/share/x" is no file "~/.local"
WRITE_VERBS = re.compile(r"(?i)\b(?:edit\w*|chang\w+|modif\w*|add(?:s|ing)?(?:\s+to)?|fix(?:es|ing)?\s+in|patch\w*|writ(?:e|es|ing|ten))\b(?![._\w/])")
READ_VERBS = re.compile(r"(?i)\b(?:read(?:s|ing)?|verif(?:y|ies|ying)|test(?:s|ing)?(?!\s+(?:in|for|that|which)\b)|see(?:s|ing)?|cit(?:e|es|ing)|check(?:s|ing)?|run(?:s|ning)?)\b(?![._\w/])")
# a verb after a negation: up to 3 words on, or a noun ("never carry a return across a seg change") up to the next comma
NEGATED = re.compile(r"(?i)\b(?:no|not|never|without|avoid(?:s|ing)?|don'?t|doesn'?t|mustn'?t|cannot|can'?t)\b(?:(?:\W+\w+){0,3}\W*|[^,;:]*\b(?:an?|the|any|or|each|every)\s+(?:\w+\s+)?)$")
HAS_NOUN = re.compile(r"(?i)\b(?:has|have|had|holds?|contains?|carr(?:y|ies)|includes?)\s+(?:an?|the|this|that|its|your)\s+$")   # "main already has the change" states a fact, "make the change" is a write

def _file_tokens(text):
    files = set()
    for tok in FILE_TOKEN.findall(text or ""):
        tok = tok.strip(".,;:()[]{}\"'`"); tok = tok[2:] if tok.startswith("./") else tok
        if tok and not tok.startswith("http") and ".." not in tok and len(tok) < 200 and not re.match(r"\d+(?:\.[a-z]+|[\d.]*)$|(?:FILE|ID|NAME)\.[a-z]+$", tok): files.add(tok)   # "1.day", "127.0.0.1" and the placeholder "FILE.name" are no files
    return files

def _intent_line_tokens(line):
    """File tokens governed by a write verb on one non-fenced line; read/verify/test/see/cite phrases are ignored."""
    files = set()
    for clause in re.split(r";|\.(?=\s|$)", allowed_text(line)):
        verbs = sorted([(m, True) for m in WRITE_VERBS.finditer(clause)] + [(m, False) for m in READ_VERBS.finditer(clause)], key=lambda x: x[0].start())
        for i, (m, is_write) in enumerate(verbs):
            before = clause[:m.start()].rsplit(";", 1)[-1][-60:]
            if not is_write or NEGATED.search(before) or HAS_NOUN.search(before): continue
            files.update(_file_tokens(clause[0 if i == 0 else m.end():verbs[i + 1][0].start() if i + 1 < len(verbs) else len(clause)]))
    return files

def body_write_files(body):
    files = set(); fence = fenced_files = files_heading = False
    for line in (body or "").splitlines():
        s = line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            fence, fenced_files, files_heading = (True, files_heading, False) if not fence else (False, False, False); continue
        if fence:
            m = re.match(r"(?i)^\s*Files\s*:\s*(.*)$", line)
            if m: fenced_files = True; files.update(_file_tokens(m[1]))
            elif fenced_files:
                if not s or re.match(r"^[A-Za-z][A-Za-z0-9 _-]*:", line): fenced_files = False
                else: files.update(_file_tokens(line))
            continue
        if re.match(r"(?i)^\s*Files\s*:\s*$", line): files_heading = True; continue
        if files_heading and s: files_heading = False
        files.update(_intent_line_tokens(line))
    return files


_ASK_ID = re.compile(r"(?i)^(?:asks?|bf)?[-_ #]*(\d+[a-z]?)$")


def ask_id(value):
    """Canonical ASKS row id in a user or brief value ('1084', 'ASKS 1084', 'asks-1084', 'bf-1084'); '' when it names no numeric ask."""
    m = _ASK_ID.fullmatch((str(value) if value is not None else "").strip())
    return m[1].lower() if m else ""


def parse_headers(text: str) -> tuple[dict[str, str], str]:
    """(headers, body): leading known `key: value` lines, then free text.

    A repeated key is task text, as in `run.take`/`swarm.header`."""
    headers: dict[str, str] = {}
    lines = (text or "").split("\n")
    i = 0
    while i < len(lines) and (m := HEADER_RE.match(lines[i])) and m[1] in KEYS and m[1] not in headers:
        headers[m[1]] = m[2].strip()
        i += 1
    return headers, "\n".join(lines[i:])

ROUTING_KEYS = ("where", "by", "tier", "pri", "priority", "after", "repo", "commit", "privacy", "campaign", "timeout")   # never run: or session:, or task text could become a command

def lift_headers(text):
    """(text, keys moved): an unknown `word: value` line ends the header, so routing lines written below it were read as task text; they go above it."""
    headers, body = parse_headers(text)
    block, gap, rest = body.partition("\n\n"); lines = block.split("\n")
    if not headers or not re.match(r"[a-z]\w*: ", lines[0]) or lines[0].split(":")[0] in KEYS: return text, []
    moved = {}
    for l in lines[1:]:
        if not (m := HEADER_RE.fullmatch(l)): break
        if m[1] in ROUTING_KEYS and m[1] not in headers and m[1] not in moved: moved[m[1]] = l
    if not moved: return text, []
    kept = [l for l in lines if l not in moved.values()]
    return "\n".join([*(text.split("\n")[:len(headers)]), *moved.values(), *kept]) + gap + rest, list(moved)

def _parse_brief(text):
    """(headers, body) of a brief, via the one header parser."""
    return parse_headers(text)

BRIEF_CACHE_LIMIT = 1000
_BRIEF_CACHE = {}
_PRIVACY_SCAN_CACHE = {}
_FINDINGS_CACHE = {}
_BRIEF_CACHE_LOCK = threading.RLock()
PRIVACY_SCAN = None   # hook set by brief_reason: text -> [(line, marker name)]

def _brief_cache_key(path):
    p = pathlib.Path(path); st = p.stat()
    return (str(p), st.st_mtime_ns, st.st_size)

def _brief_cache_trim(cache):
    while len(cache) > BRIEF_CACHE_LIMIT:
        cache.pop(next(iter(cache)))

def without_retry_note(text):
    return re.sub(r"(?m)^Previous attempt on \S+ failed \(.+?\)(?:: .*)?\. Try a different approach and fix this before ending\.$\n?", "", text)


def _read_brief_entry(path):
    p = pathlib.Path(path); key = _brief_cache_key(p)
    with _BRIEF_CACHE_LOCK:
        if (hit := _BRIEF_CACHE.get(key)) is not None:
            return hit
        text = p.read_text(errors="replace"); headers, body = parse_headers(text)
        entry = (text, headers, body)
        _BRIEF_CACHE[key] = entry; _brief_cache_trim(_BRIEF_CACHE)
        return entry

def _read_brief_cached(path):
    text, headers, _body = _read_brief_entry(path)
    return text, headers

def _privacy_scan_cached(path):
    p = pathlib.Path(path); key = _brief_cache_key(p)
    with _BRIEF_CACHE_LOCK:
        if (hit := _PRIVACY_SCAN_CACHE.get(key)) is not None:
            return list(hit)
        text, _headers, _body = _read_brief_entry(p)
        hits = tuple(PRIVACY_SCAN(text) if PRIVACY_SCAN else ())
        _PRIVACY_SCAN_CACHE[key] = hits; _brief_cache_trim(_PRIVACY_SCAN_CACHE)
        return list(hits)

def _findings_cached(path, check_cwd=True):
    """findings() for a brief file, kept while its (path, mtime, size) is unchanged."""
    p = pathlib.Path(path); key = _brief_cache_key(p) + (check_cwd,)
    with _BRIEF_CACHE_LOCK:
        if (hit := _FINDINGS_CACHE.get(key)) is not None:
            return list(hit)
        text, _headers, _body = _read_brief_entry(p)
        out = tuple(findings(text, check_cwd=check_cwd))
        _FINDINGS_CACHE[key] = out; _brief_cache_trim(_FINDINGS_CACHE)
        return list(out)

def _invalidate_brief_cache(path):
    prefix = str(pathlib.Path(path))
    with _BRIEF_CACHE_LOCK:
        for cache in (_BRIEF_CACHE, _PRIVACY_SCAN_CACHE, _FINDINGS_CACHE):
            for k in [k for k in cache if k[0] == prefix]:
                cache.pop(k, None)

def options(headers: dict[str, str]) -> dict[str, str]:
    """Task options from parsed headers: everything except cwd/lane, with pri canonicalized to priority."""
    out = {k: v for k, v in (headers or {}).items() if k not in ("cwd", "lane")}
    if "pri" in out:
        out["priority"] = out.pop("pri")
    return out


def review_sha(text: str) -> str:
    """The commit a review brief explicitly says it reviews, else ''."""
    for p in (r"(?m)^commit:\s*([0-9a-f]{7,40})\b", r"\b(?:at )?head\s+([0-9a-f]{7,40})\b", r"\bcommit\s+([0-9a-f]{7,40})\b", r"\bat\s+([0-9a-f]{40})\b", r"\.\.([0-9a-f]{7,40})\b"):
        if m := re.search(p, text or "", re.I): return m[1]
    return ""


def same_commit(a: str, b: str) -> bool:
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def parse(text: str) -> Brief:
    """Parse `text` into a `Brief` (header order preserved)."""
    headers, body = parse_headers(text)
    return Brief(headers=headers, body=body, raw=text if text is not None else "")

def render(brief: Brief) -> str:
    """Rebuild the brief text from a `Brief`; inverse of `parse` for well-formed input."""
    head = "\n".join(f"{k}: {v}" for k, v in brief.headers.items())
    return head + "\n" + brief.body if head else brief.body

def _privacy_hit(text):
    try:
        return bool(PRIVACY_HIT(text or "")) if PRIVACY_HIT else False
    except Exception:
        return False

def _key(line: str) -> str:
    """What a wrong header line said instead of cwd:/lane:, e.g. 'tier:'."""
    s = (line or "").strip()
    if _privacy_hit(s):
        return "<private line>"
    if s == "---":
        return "--- frontmatter"
    if ":" in line:
        return line.split(":", 1)[0].strip() + ":"
    return repr(s[:40])

def first_line(line: str) -> str:
    if _privacy_hit((line or "").strip()):
        return f"{FIRST_LINE}:, got <private line> (first two lines are cwd: then lane:)"
    return f"{FIRST_LINE}:, got {_key(line)} (first two lines are cwd: then lane:)"

def second_line(line: str) -> str:
    if _privacy_hit((line or "").strip()):
        return f"{SECOND_LINE}:, got <private line> (first two lines are cwd: then lane:)"
    return f"{SECOND_LINE}:, got {_key(line)} (first two lines are cwd: then lane:)"

def session_reason(sess: str) -> str:
    return "" if SESSION_RE.fullmatch(sess or "") else f"{BAD_SESSION}: {sess!r} must match [a-z0-9][a-z0-9-]* (a session name)"

def findings(text: str, *, check_cwd: bool = True) -> list[tuple[int, str, str]]:
    """[(line number, exact line, named reason)] a runner's take() would refuse, in order."""
    lines = (text or "").split("\n")
    if len(lines) < 3:
        n = max(1, len([ln for ln in lines if ln.strip()]))
        return [(n, lines[n - 1] if n <= len(lines) else "", FEWER_LINES)]
    out: list[tuple[int, str, str]] = []
    if not lines[0].startswith("cwd:"):
        out.append((1, lines[0], first_line(lines[0])))
    if not lines[1].startswith("lane:"):
        out.append((2, lines[1], second_line(lines[1])))
    if out:
        return out
    cwd = lines[0].split(":", 1)[1].strip()
    if not cwd:
        out.append((1, lines[0], NO_CWD))
    elif check_cwd and not os.path.isdir(cwd):
        why = f"{CWD_NOT_DIR}: {cwd}"
        out.append((1, lines[0], f"{CWD_NOT_DIR}: <private path>" if _privacy_hit(cwd) else why))
    if not "\n".join(lines[2:]).strip():
        out.append((3, lines[2] if len(lines) > 2 else "", EMPTY_TASK))
    return out

def header_reason(text: str) -> str:
    """The first named reason take() would park this brief for, or '' when its header is usable."""
    found = findings(text)
    return found[0][2] if found else ""

def named(why):
    """A bad-brief reason is never empty: keep the detail, name the old generic parser messages."""
    t = re.sub(r"\s+", " ", str(why or "")).strip()
    for old, new in _LEGACY:
        if old in t:
            return new if t == old else f"{new}: {t}"
    return t or "unparsed brief: no reason from the parser"

def cause(reason):
    """Cause class for a named reason, '' when the text names none (the caller may still use old loose hints)."""
    r = (reason or "").strip().lower()
    for name, c in CAUSES:
        if r.startswith(name.lower()):
            return c
    return ""

def fix(reason):
    """The exact fix for a named reason, '' when it names none."""
    r = (reason or "").strip().lower()
    for name, text in FIXES.items():
        if r.startswith(name.lower()):
            return text
    return ""

DELIVERABLE_RE = re.compile(r"(?i)\b(commit\w*|report\w*|verdict|output|reports/|diff|patch)\b")
DELIVERABLE_LINE = "Deliverable: commit your change on your branch, or write a named report file; end with its path. If you cannot do the task, make its verdict a line starting BLOCKED: <reason>."
REPORT_DELIVERABLE_LINE = "Deliverable: give the answer in your final reply, or write a named report file; end with its path. If you cannot do the task, make its verdict a line starting BLOCKED: <reason>."
def with_deliverable_line(text: str, review="build") -> str:
    """Append one default deliverable line to a non-review brief that names none; scan, plan and report-only text get a report line with no commit."""
    kind = "review" if review is True else ("build" if review is False else str(review))
    if not text or kind == "review": return text
    report_only = kind in ("scan", "plan") or bool(_config.REPORT_ONLY_TEXT.search(text) or _config.WRITES_NOTHING.search(text))
    if (re.search(r"(?i)(?:reports?/|\.(?:md|tsv|csv|json|txt)\b|\b(?:report|output)\s*:)", text) if report_only else DELIVERABLE_RE.search(text)): return text
    line = REPORT_DELIVERABLE_LINE if report_only else DELIVERABLE_LINE
    return text if line in text or (report_only and DELIVERABLE_LINE in text) else text.rstrip("\n") + "\n" + line + "\n"
def deliverable_warning(text: str) -> str:
    """Warn (never refuse) when a brief does not say what to leave behind: a commit or the named report file."""
    if DELIVERABLE_RE.search(text or ""): return ""
    return "warning: brief does not say what to leave behind; name the commit/branch change or the report file the job must write (a run that leaves neither gives nothing usable)"

HOST_PATH = re.compile(r"(?<![\w./~-])~(?:/[^\s'\"`<>|;,\[\]()]*|[A-Za-z0-9_.-]+(?:/[^\s'\"`<>|;,\[\]()]*)?)|(?:\$\{?HOME\}?|/(?:home|Users|root|srv|mnt|media)/)[^\s'\"`<>|;,\[\]()]+")
URL_TOKEN = re.compile(r"(?i)\b(?:https?|ftp)://(?:[^\s'\"`<>|;,\[\]():]|[,:()\[\]](?=[^\s/'\"`<>|;,\[\]():]))+|\bwww\.(?:[^\s'\"`<>|;,\[\]():]|[,:()\[\]](?=[^\s/'\"`<>|;,\[\]():]))+")
PRIVATE_HEADER = re.compile(r"(?m)^privacy:[ \t]*private[ \t]*$")

def outside_host_paths(text: str, cwd: str = "") -> list[str]:
    """Absolute or ~ paths the text names outside `cwd`: host data a box job cannot see."""
    try: here = pathlib.Path(cwd).expanduser().resolve() if cwd else None
    except (OSError, RuntimeError): here = None
    out: list[str] = []
    for raw in HOST_PATH.findall(allowed_text(URL_TOKEN.sub(" ", text or ""))):
        raw = raw.rstrip(".,:;?!'\"`)]}>")
        if not raw or any(c in raw for c in "*?[]"): continue
        try:
            expanded = os.path.expanduser(os.path.expandvars(raw))
            if raw.startswith("~") and expanded.startswith("~"): continue
            p = pathlib.Path(expanded).resolve()
        except (OSError, RuntimeError): continue
        if here and (p == here or here in p.parents): continue
        if str(p) not in out: out.append(str(p))
    return out

def host_data_warning(text: str) -> str:
    """Warn (never refuse) when a brief that will not run on this host names host data outside its cwd."""
    headers, _ = parse_headers(text)
    if (headers.get("where") or "").strip() == "host": return ""
    paths = outside_host_paths(text, headers.get("cwd", ""))
    if not paths: return ""
    return f"warning: brief names host data outside its cwd: {', '.join(paths[:3])}; without where: host the job runs off this host, which sees only its cwd and the files it ships, so that data is missing and the result unknown"

def private_host_warning(text: str) -> str:
    """Warn (never refuse) when where: host + privacy: private runs as a jailed job user whose session records are not measured."""
    headers, _ = parse_headers(text)
    if (headers.get("where") or "").strip() != "host" or not PRIVATE_HEADER.search(text or ""): return ""
    cwd = (headers.get("cwd") or "").strip() or "cwd"
    records = os.path.expanduser("~/.claude/projects")
    return f"warning: where: host with privacy: private runs as a jailed job user with no session records under {records} (cwd {cwd}, measured n=0), so the run ends ok with nothing to prove it read the private data; use a normal private lane or expect the result to be unverifiable"

def unreadable_host_paths(text: str) -> list[str]:
    """Host paths named outside cwd by a where: host + privacy: private brief: the jailed job user cannot read them."""
    headers, _ = parse_headers(text)
    if (headers.get("where") or "").strip() != "host" or not PRIVATE_HEADER.search(text or ""): return []
    return outside_host_paths(text, headers.get("cwd", ""))

def unreadable_host_error(text: str) -> str:
    """Why a where: host + privacy: private brief cannot run: it names host paths its jailed job user cannot read."""
    paths = unreadable_host_paths(text)
    if not paths: return ""
    return f"unreadable host path for where: host with privacy: private (jailed job user sees only its cwd): {', '.join(paths[:3])}; move the data under cwd or use a normal private lane"

def problems(text: str, *, check_cwd: bool = True) -> list[str]:
    """Why this brief would not run as written ([] when it is fine).

    Reproduces `swarm.problems` for the checks that need no config or queue:
    header shape, cwd, priv_reports, the option values and the task text. Checks
    that need the routing config, the queue or a job id (lane membership, frame,
    `after:`, rv repo/commit, id) are the caller's."""
    headers, _body = parse_headers(text)
    err = [why for _ln, _line, why in findings(text, check_cwd=check_cwd)]
    nbytes = len((text or "").encode())
    if nbytes > MAX_BRIEF:
        err.append(f"brief is {nbytes} bytes, cap {MAX_BRIEF}: split it into atomic briefs")
    cwd = pathlib.Path(headers.get("cwd", "").strip())
    for m in PRIV_REPORT_REL.finditer(text or ""):
        rel = m.group(0).rstrip(".,;:()[]{}")
        err.append(f"{rel} is relative; write the report to {PRIV_REPORT / m[1].rstrip('.,;:()[]{}')}")
    if not cwd.is_absolute():
        err.append(f"cwd {headers.get('cwd')!r} is not an absolute path")
    elif check_cwd and not cwd.is_dir() and not any(x.startswith(CWD_NOT_DIR) for x in err):
        err.append(f"cwd {headers.get('cwd')!r} is not a directory")
    if "by" in headers and not re.fullmatch(r"[\w.:-]+", headers["by"]):
        err.append(f"by {headers['by']!r} must match [A-Za-z0-9_.:-]+")
    if headers.get("where") not in (None, "host", "sandbox", "sandbox-or-local"):
        err.append("where must be host, sandbox or sandbox-or-local")
    if why := unreadable_host_error(text): err.append(why)
    try:
        where_lanes = settings.get("brief.where_without_run_lanes", _config.load())
        ignored = settings.get("brief.ignored_lane_pins", _config.load()) or []
    except (Exception, SystemExit):
        where_lanes, ignored = settings.SETTINGS["brief.where_without_run_lanes"][0], []
    if headers.get("where") not in (None, "host") and not headers.get("run") and headers.get("lane") not in where_lanes and headers.get("lane") not in ignored:
        err.append("where needs run: CMD (any lane) or a lane in brief.where_without_run_lanes")
    if headers.get("parallel") not in (None, "yes", "no"):
        err.append("parallel must be yes or no")
    if headers.get("review") not in (None, "none", "owner"):
        err.append("review must be none or owner")
    if headers.get("preflight") not in (None, "off", "shadow", "enforce"):
        err.append("preflight must be off, shadow or enforce")
    if (w := headers.get("worktree")) and (w in (".", "..") or not re.fullmatch(r"[\w.-]+", w)):
        err.append(f"worktree {w!r} must be a simple name")
    if "cache" in headers:
        c = headers["cache"].strip()
        parts = c.replace("\\", "/").split("/")
        if not c or os.path.isabs(c) or ".." in parts:
            err.append(f"cache {c!r} must be a folder path inside the repo (no absolute path or ..)")
    if (br := headers.get("branch")) and _bad_branch(br):
        err.append(f"branch {br!r} is not a git branch name")
    if headers.get("check") is not None and not headers["check"].strip():
        err.append("check: needs a command")
    if headers.get("output") is not None and not headers["output"].strip():
        err.append("output: needs a path")
    elif (out := headers.get("output")) and (out in (".", "..") or out.endswith("/") or ("/" not in out and "." not in pathlib.PurePosixPath(out).name)):
        err.append(f"output: {out} is not a file path; " + ("leave the line out when the job writes no file" if out.lower() in ("none", "no", "n/a", "stdout") else f"name the file to write, for example reports/{out}.md"))
    if headers.get("session") and (why := session_reason(headers["session"])):
        err.append(why)
    b = _body.strip()
    if len(b) < 20 or b.startswith("-") or re.fullmatch(r"(--?\w+\s*)+", b):
        err.append(f"task text {b[:30]!r} is not a task (flag-like or empty)")
    return err

def is_checkout(cwd: str) -> bool:
    """True when cwd is inside a git work tree; a missing cwd or unreadable git is not called out here."""
    p = os.path.expanduser(str(cwd or "").strip())
    if not p or not os.path.isdir(p): return True
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", p, "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError, ValueError):
        return True
    return r.returncode == 0 and r.stdout.strip() == "true"

def _bad_branch(br: str) -> bool:
    if br.startswith("-") or br == "HEAD":
        return True
    try:
        r = subprocess.run(["git", "check-ref-format", f"refs/heads/{br}"],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode != 0

def repair(text: str) -> tuple[str, list[str]]:
    """Apply the mechanical fixes a brief may need; returns (text, notes).

    Normalizes BOM and line endings, puts `cwd:` first and `lane:` second, makes
    a relative cwd absolute when that directory exists, and adds `lane: any` when
    a cwd is present but the lane line is missing. Notes name each change."""
    notes: list[str] = []
    t = text if text is not None else ""
    changed = False
    if t.startswith("\ufeff"):
        t = t[1:]
        notes.append("stripped BOM")
        changed = True
    norm = t.replace("\r\n", "\n").replace("\r", "\n")
    if norm != t:
        t = norm
        notes.append("normalized line endings")
        changed = True
    headers, body = parse_headers(t)
    cwd = headers.get("cwd", "").strip()
    if cwd and not os.path.isabs(os.path.expanduser(cwd)):
        expanded = os.path.abspath(os.path.expanduser(cwd))
        if os.path.isdir(expanded):
            headers["cwd"] = expanded
            notes.append(f"made cwd absolute: {expanded}")
            changed = True
    order = ["cwd", "lane", *[k for k in headers if k not in ("cwd", "lane")]]
    ordered = {k: headers[k] for k in order if k in headers}
    if list(ordered) != list(headers):
        headers = ordered
        notes.append("reordered headers: cwd then lane")
        changed = True
    if "cwd" in headers and "lane" not in headers:
        items = list(headers.items())
        items.insert(1, ("lane", "any"))
        headers = dict(items)
        notes.append("added lane: any")
        changed = True
    if not changed:
        return text, notes
    return render(Brief(headers=headers, body=body)), notes

def _git_text(repo, *args):
    """Missing checkout hints are harmless, so any read failure yields empty text."""
    try:
        r = _config.git_process(repo, *args, text=True, stdin=subprocess.DEVNULL, timeout=20)
    except (OSError, Exception):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""

def _repo_candidates(conf, cwd):
    """Known git checkouts near the missing cwd or named by the routing config (existing repos only)."""
    out = []
    def add(p):
        if not p: return
        p = os.path.realpath(os.path.expanduser(str(p)))
        if (os.path.isdir(os.path.join(p, ".git")) or os.path.isfile(os.path.join(p, ".git"))) and p not in out:
            out.append(p)
    if conf is None and CONF_LOADER is not None:
        try: conf = CONF_LOADER()
        except Exception: conf = {}
    conf = conf or {}
    if REPO_CANDIDATES is not None:
        try:
            for p in REPO_CANDIDATES(conf): add(p)
        except Exception as exc: logging.getLogger(__name__).debug("repo candidates failed: %s", type(exc).__name__)
    R = conf.get("repos") or {}
    roots = [os.path.expanduser(str(R.get("workspace") or "")), os.path.expanduser("~"), *map(os.path.expanduser, _config.site("workspace_roots"))]
    for root in dict.fromkeys(x for x in roots if x):
        try: kids = os.listdir(root)
        except OSError: continue
        for k in kids: add(os.path.join(root, k))
    cur = os.path.dirname(os.path.abspath(cwd).rstrip("/"))
    for _ in range(4):
        if not cur or cur == "/": break
        if os.path.isdir(cur):
            add(cur)
            try:
                for k in os.listdir(cur): add(os.path.join(cur, k))
            except OSError: pass
        cur = os.path.dirname(cur)
    return out

def _common_git_dir(repo):
    """The git dir that holds repo's branches, read from disk; a linked worktree's .git file points at it."""
    g = os.path.join(repo, ".git")
    if os.path.isdir(g): return g
    try:
        with open(g) as f: gd = os.path.join(repo, f.read().strip().removeprefix("gitdir:").strip())
    except OSError: return ""
    try:
        with open(os.path.join(gd, "commondir")) as f: gd = os.path.join(gd, f.read().strip())
    except OSError: pass
    return os.path.normpath(gd)

def _has_branch(repo, branch, packed):
    """No git process: claim asks this for every candidate checkout while it holds the start lock.
    packed: {git dir: packed-refs text} shared by one search."""
    g = _common_git_dir(repo)
    if not g: return False
    if any(os.path.isfile(os.path.join(g, "refs", d, branch)) for d in ("heads", "archive")): return True
    if g not in packed:
        try:
            with open(os.path.join(g, "packed-refs")) as f: packed[g] = f.read()
        except OSError: packed[g] = ""
    return any(f"refs/{d}/{branch}\n" in packed[g] for d in ("heads", "archive"))

def worktree_repo(cwd, tid="", text="", conf=None):
    """Owning repo of a removed worktree path when git evidence (worktree admin, branch ref or Repo name) names one, else ''."""
    rp = os.path.realpath(os.path.expanduser(str(cwd or "")))
    if not rp or rp == "/": return ""
    cands = _repo_candidates(conf, rp)
    for repo in cands:
        try: names = os.listdir(os.path.join(repo, ".git", "worktrees"))
        except OSError: continue
        for n in names:
            try: gd = open(os.path.join(repo, ".git", "worktrees", n, "gitdir")).read().strip()
            except OSError: continue
            if not os.path.isabs(gd): gd = os.path.normpath(os.path.join(repo, gd))
            if os.path.realpath(os.path.dirname(gd)) == rp: return repo
    base = os.path.basename(rp.rstrip("/"))
    branches = [m[1] for m in re.finditer(r"(?m)^branch:[ \t]*(\S+)", text or "")]
    branches += re.findall(r"\blane/[A-Za-z0-9._-]+-swarm\b", text or "")
    for seed in (tid, re.sub(r"-(?:cont|retry|rq|again)+$", "", tid or "")):
        if seed: branches.append(f"lane/{seed}-swarm")
    branches = list(dict.fromkeys(branches))
    names = set()
    if m := re.search(r"(?mi)^[ \t]*Repo:?[ \t]+([A-Za-z0-9._-]+)", text or ""): names.add(m[1])
    if base.startswith("train-"): names.add(base[6:])
    by_branch, by_name, packed = [], [], {}
    for repo in cands:
        rb = os.path.basename(repo)
        if rb and (rb in names or base == rb or base.endswith("-" + rb) or base.startswith(rb + "-")): by_name.append(repo)
        if any(_has_branch(repo, br, packed) for br in branches): by_branch.append(repo)
    if len(by_branch) == 1: return by_branch[0]
    both = [r for r in by_branch if r in by_name]
    if len(both) == 1: return both[0]
    if len(by_name) == 1: return by_name[0]
    return ""

def repair_cwd(text, tid="", conf=None):
    """Rewrite a missing cwd: that is a removed worktree to the repo it came from when known; unchanged otherwise."""
    lines = (text or "").split("\n")
    if not lines or not lines[0].startswith("cwd:"): return text
    raw = lines[0].split(":", 1)[1].strip()
    if not raw or os.path.isdir(os.path.expanduser(raw)): return text
    repo = worktree_repo(raw, tid, text, conf)
    if not repo: return text
    lines[0] = f"cwd: {repo}"
    return "\n".join(lines)

def brief_text(root, stem, dirs=("done", "queue", "taken", "queue-parked"), limit=None):
    """The first brief file named stem in dirs, else ''."""
    for d in dirs:
        try: t = (pathlib.Path(root) / d / f"{stem}.md").read_text(errors="replace")
        except OSError: continue
        return t[:limit] if limit else t
    return ""


_REVIEW_CHAIN = re.compile(r"(?:-(?:cont|retry\d*|rq\d*|r\d+|t\d+|again\d*))+$")

def brief_review(root, tid, extra=()):
    """The `review:` header value (none/owner) for tid, its logical base or an explicit continuation extra, else ""."""
    root, seen = pathlib.Path(root), set()
    for bid in dict.fromkeys(x for x in (tid, _REVIEW_CHAIN.sub("", tid or ""), *extra) if x):
        for d in ("done", "taken", "queue", "queue-merged", "queue-parked"):
            try: text = (root / d / f"{bid}.md").read_text(errors="replace")
            except OSError: continue
            if v := parse_headers(text)[0].get("review", "").strip().lower(): seen.add(v)
    return "owner" if "owner" in seen else "none" if "none" in seen else ""

_CHAIN_BASE = re.compile(r"(-cont|-retry|-rq\d*|-again\d*|-r\d+)+$")

def repeat_bounce(root, tid, reason):
    """True when BRIEFS.tsv already holds a bounce of the same base id (queue.base folding) for the same reason."""
    try:
        lines = (pathlib.Path(root) / "BRIEFS.tsv").read_text(errors="replace").splitlines()
    except OSError:
        return False
    base_id = _CHAIN_BASE.sub("", tid or "")
    rx = re.compile(r"bounced \(([^)]+)\)")
    for line in lines:
        f = line.split("\t")
        if len(f) > 3 and f[1] == "bounced" and _CHAIN_BASE.sub("", f[2] or "") == base_id:
            m = rx.search(f[3] or "")
            if m and (m[1] or "").strip() == (reason or "").strip():
                return True
    return False


def brief_bounces(root, ids):
    """Last recorded rejection for each requested brief."""
    notes = {}
    try:
        with (root / "BRIEFS.tsv").open(errors="replace") as rows:
            for row in rows:
                fields = row.rstrip("\n").split("\t", 3)
                if len(fields) == 4 and fields[1] == "bounced" and fields[2] in ids:
                    notes[fields[2]] = fields[3]
    except OSError: pass
    return notes
