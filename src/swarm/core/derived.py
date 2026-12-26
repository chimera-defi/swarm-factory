"""The job a brief derives from, for privacy inheritance: rv/resolver/fix/continuation/retry/redo ids and batch members."""
import functools, os, pathlib, re, subprocess

from swarm.core import brief as _brief
from swarm.core import privacy as _privacy

PLACES = ("done", "taken", "queue", "queue-merged", "queue-parked", "queue-rejected")
CHAIN_TOKEN = re.compile(r"(-cont|-retry\d*|-rq\d*|-again\d*|-r\d+)$")
REVIEW = re.compile(r"^rv\d*-(.+?)(?:-nodiff)?$")
RESOLVER = re.compile(r"^(?:resb?|rbb?)-")
PART = re.compile(r"^(.*?)-(?:s\d+|p\d+|merge)$")
BRANCH = re.compile(r"\blane/([A-Za-z0-9][A-Za-z0-9._-]*)-(?:swarm|train|rs)\b")
MEMBERS = re.compile(r"(?m)\bMembers:\s*([^\n]+?)(?:\.\s|\.$|$)")
INTENT = re.compile(r"Branch intent \(brief ([^)\s]+)\)")
ID_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _chain_once(tid):
    m = CHAIN_TOKEN.search(tid or "")
    return tid[:m.start()] if m and m.start() else ""


def source_ids(tid, text=""):
    """Ids this derived brief may inherit privacy from, nearest first: chain predecessors, review/resolver/fix targets,
    lane branches named in the text, and members folded into a batch. Missing ids are harmless; lookup decides."""
    out, seen = [], set()

    def clean(x):
        return (x or "").strip().strip("`',.;)")

    def add(x):
        x = clean(x)
        if x != tid and ID_OK.fullmatch(x) and x not in seen:
            seen.add(x); out.append(x); return True
        return False

    def walk(x, depth=0):
        x = clean(x)
        if depth > 5 or not x:
            return
        add(x)
        base = x
        while prev := _chain_once(base):
            if add(prev):
                walk(prev, depth + 1)
            base = prev
        candidates = []
        for probe in dict.fromkeys((x, base)):   # rv-foo-cont reviews foo-cont; its chain predecessor rv-foo reviews foo
            if m := REVIEW.match(probe):
                candidates.append(m.group(1))
            if probe.startswith(("res-", "resb-", "rb-", "rbb-")):
                candidates.append(RESOLVER.sub("", probe, count=1))
            if probe.startswith("fx-"):
                candidates.append(probe[3:])
            if m := PART.match(probe):
                candidates.append(m.group(1))
        for cand in candidates:
            if add(cand):
                walk(cand, depth + 1)

    walk(tid)
    for branch in BRANCH.findall(text or ""):
        walk(branch, 1)
    for row in MEMBERS.findall(text or ""):
        for member in row.split(","):
            walk(member, 1)
    for x in INTENT.findall(text or ""):
        walk(x, 1)
    return out


def _source_file(root, sid):
    for place in PLACES:
        p = root / place / f"{sid}.md"
        if p.is_file():
            return p
    return None


@functools.lru_cache(maxsize=512)
def _owning_repo(path):
    """The real checkout that owns a worktree path, or '' outside git; local git only, never a network operation."""
    try:
        r = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode:
        return ""
    d = os.path.normpath(r.stdout.strip())
    return os.path.dirname(d) if os.path.basename(d) == ".git" else ""


def _source_paths(text):
    try:
        headers, _body = _brief.parse_headers(text)
    except (OSError, ValueError, TypeError):
        headers = {}
    out = []
    for key in ("cwd", "repo"):
        raw = (headers.get(key) or "").strip()
        if not raw and (m := re.search(rf"(?m)^{key}:[ \t]*(\S+)", text or "")):   # legacy --- frontmatter
            raw = m[1].strip()
        if not raw and key == "cwd" and (m := re.search(r"(?m)^Repo:?[ \t]+(\S+)", text or "")):
            raw = m[1].rstrip(".,;:")
        if not raw:
            continue
        path = os.path.expanduser(raw)
        out.append(path)
        if os.path.isdir(path) and (repo := _owning_repo(path)):
            out.append(repo)
    return tuple(dict.fromkeys(out))


def private_sources(root, tid, text="", conf=None):
    """Source ids found in this root whose own brief is private by privacy.source_private."""
    root = pathlib.Path(root)
    out = []
    pending = source_ids(tid, text)
    seen = {tid, *pending}
    for sid in pending:
        if not (p := _source_file(root, sid)):
            continue
        try:
            src = p.read_text(errors="replace")
        except OSError:
            continue
        if _privacy.source_private(src, _source_paths(src), conf):
            out.append(sid)
        else:
            # A headerless batch or resolver may name its source only in its body.
            for parent in source_ids(sid, src):
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
    return out


def inherited_private(root, tid, text="", conf=None):
    """True when any source job of tid is private, whether or not this derived brief carries the header itself."""
    return bool(private_sources(root, tid, text, conf))


def private_reason(root, tid, text="", conf=None):
    """A short block reason naming the private source, or ''."""
    hits = private_sources(root, tid, text, conf)
    return "private source " + ",".join(hits[:3]) if hits else ""


def mark_derived(root, tid, text, conf=None):
    """Put PRIVACY_HEADER in a derived brief whose own scan or any source job is private; no scan rule is duplicated here."""
    if _privacy.source_private(text, (), conf) or inherited_private(root, tid, text, conf):
        return _privacy.mark_private(text)
    return text
