"""Which briefs may run off this host: what a brief names that only this host holds, the files and done reports a box may be sent, and why a pin stays. The runner module arrives through configure()."""
import functools, os, pathlib, re, time
from swarm.core.brief import allowed_text
from . import mirror
_run = None
def configure(run_module=None):
    global _run
    if run_module is None: return
    _run = run_module
    _shippable.clear(); _needs.clear(); live_file_named.cache_clear()
PATH_END = ".,:;?!”’"
HOME_PATH = re.compile(r"(?:~|/)[^\s'\"`<>|;,()\[\]]+")
HOST_TOOLS = re.compile(r"(?i)(?<![\w/.-])(systemctl|journalctl|tmux|localhost|127\.0\.0\.1|git (?:push|merge|fetch|pull)|origin|gh (?:pr|api|run)|merge into|you own landing|crss [a-z]+|swarm (?:add|status|pulse|drop|deploy|restart|train))\b|(\$HOME)\b")
READ_ONLY = ("rv", "sec-", "hunt-")
SECRET_PATH = re.compile(r"(?i)(^|/)([^/]*secret[^/]*|private|priv_reports|auth\.json|(?!\.sessions/|\.claude/(?:worktrees|skills)/)\.[^/]+|[^/]*(credential|cookie|wallet|token)[^/]*|[^/]*\.(pem|key|env)|[^/]*\.env\.[^/]*)(/|$)")
SECRET_TEXT = re.compile(r"(?i)\b(glpat-|npm_[a-z0-9]{20}|_authToken|machine\s+\S+\s+login|bearer\s+[\w.-]{12})|\bpassword\s+\S|(passw(or)?d|passphrase|pwd|_pass|secret|api[_-]?key|access[_-]?key|private[_-]?key|token(?!s))\w{0,40}[\x22'`]?(\s{0,9}:\s{0,9}\w{1,20})?\s{0,9}[:=]\s{0,9}[\x22']?[^\s\x22',]{6}")
SHIP_MAX = 500_000
_shippable = {}
def box_ships_file(p, orig=None):
    try:
        if (orig or p).is_symlink() or not p.is_file(): return False
        st = p.stat(); key = (str(p), st.st_mtime_ns, st.st_size)
        if key in _shippable: return _shippable[key]
        try: text = p.read_text(encoding="utf-8") if st.st_size <= SHIP_MAX and not SECRET_PATH.search(str(p)) else None
        except UnicodeDecodeError: text = None
        ok = text is not None and _run.scrub(text) == text and not _run.routing.privacy_unsafe(text) and not SECRET_TEXT.search(text)
        if len(_shippable) > 5000: _shippable.clear()
        _shippable[key] = ok; return ok
    except OSError: return False
def read_only_job(tid):
    return _run.base(str(tid or "")).startswith(READ_ONLY)
_needs = {}
def host_need(tid, cwd, body, opts):
    key, now = (tid, hash(body), cwd), time.time()
    if key in _needs and now - _needs[key][1] <= 300: return _needs[key][0]
    if len(_needs) > 2000: _needs.clear()
    why = opts.get("host_why") or ""
    if not why:
        if not read_only_job(tid): why = "changes files"
        elif opts.get("session"): why = "crss session"
        elif m := HOST_TOOLS.search(body): why = f"uses {m[1] or m[2]}"
        elif not _run.git(cwd, "rev-parse", "--show-toplevel"): why = "no git tree"
        elif live := live_file_named(cwd, body, True): why = live
        elif host_file_brief({"id": tid, "cwd": cwd, "brief": body}): why = "names a host path"
        else:
            home = pathlib.Path.home().resolve()
            for orig, p in named_paths(body):
                if (p.is_relative_to(home) and p.parent.is_dir() and not p.exists()) or (not p.is_relative_to(home) and p.exists() and p != pathlib.Path("/tmp") and p.parts[1:2] not in (("usr",), ("bin",), ("dev",))):
                    why = "writes a host path" if p.is_relative_to(home) else "names a host path"; break
    _needs[key] = (why, now); return why
def named_paths(text):
    for raw in HOME_PATH.findall(text or ""):
        orig = pathlib.Path(os.path.expanduser(raw.rstrip(PATH_END)))
        try:
            if orig.is_absolute() and orig != pathlib.Path("/"): yield orig, orig.resolve()
        except (OSError, RuntimeError): continue
def box_ships_report(p, orig=None):
    try:
        if (orig or p).is_symlink() or p.suffix != ".md" or not p.is_file(): return False
        top = _run.git(p.parent, "rev-parse", "--show-toplevel")
        return bool(top) and pathlib.Path(top).resolve() / "done" == p.parent
    except OSError: return False
def done_reports_named(text, read_only=False):
    out, seen, home = [], set(), pathlib.Path.home().resolve()
    for orig, p in named_paths(text):
        if p in seen or not (box_ships_report(p, orig) or (read_only and p.is_relative_to(home) and box_ships_file(p, orig))): continue
        seen.add(p); out.append(str(p))
    return out
BOX_REPORTS = "/tmp/swarm-reports"
def box_report(hp):
    return BOX_REPORTS + str(hp)
def box_brief(text, files):
    def sub(m):
        raw = m[0].rstrip(PATH_END)
        try: p = str(pathlib.Path(os.path.expanduser(raw)).resolve())
        except (OSError, RuntimeError): return m[0]
        return box_report(p) + m[0][len(raw):] if p in files else m[0]
    return HOME_PATH.sub(sub, text or "") if files else text
HOST_SAID = re.compile(r"(?im)(?:^|[.;:]\s+)where:\s*host\b")
REF_READS = re.compile(r"(?i)(?<![\w/.-])(git (?:for-each-ref|show-ref|ls-remote)|git branch\b(?![ ]\w)|git tag\b(?![ ]\w)|rev-list --all|git log --all|git stash list)\b")
_REF_GLOB_CARRY = re.compile(r"refs/heads/[\w./-]*\*")
_CODE_USE = r"""(?i)\bsame(?::[^\n]*?)? NAME (?:lines|text)\b|\bsame (?:state )?keys in NAME|\b(?:nor|never reach) (?:[\w ./-]+, )*NAME|\bdirect [`"]*NAME|NAME[`"]* (?:readers?|writers?|parsers?|parsing|literals?)\b|\bhardcode[sd]? (?:[`"]*[\w.]+[`"]*,? (?:or |and )?)*?[`"]*NAME|"NAME"(?=`?(?:,? (?:and |or )?`?"[\w.]+"`?)*,? (?:filename )?(?:literals?|strings)\b)"""   # plainly about code; any other wording needs the file
@functools.lru_cache(maxsize=2048)
def live_file_named(cwd, body, dirs=False):
    marks = PATH_END.replace(".", "") + "`'\"()*"
    words = dict.fromkeys(x.lstrip(marks).rstrip(marks + ".").removeprefix("./") for x in allowed_text(body).split())
    def there(w):
        try: return getattr(pathlib.Path(cwd or "/nowhere") / w, "exists" if dirs else "is_file")()
        except OSError: return False
    here = [w for w in words if ("." in w or "/" in w) and not w.startswith(("/", "~", "-", "..", ".git", ".venv")) and len(w) < 200 and there(w) and (dirs or "/" in w or not w.endswith((".tsv", ".db", ".txt", ".json")) or not there("src/swarm/boxes/offload.py") or re.search(rf"(?<!\w){re.escape(w)}(?!\w)", re.sub(_CODE_USE.replace("NAME", re.escape(w)), " ", allowed_text(body))))]
    if not here or not _run.git(cwd, "rev-parse", "--show-toplevel"): return ""
    return next((f"names {w}, which git does not hold" for w in here if not _run.git(cwd, "ls-files", "--", w)), "")
def host_file_brief(task, tree=None, home=None):
    return _paths(task, tree, home)[0]
def same_path_brief(task, tree=None, home=None):
    """Runs off this host only because a box holds the same paths: it goes to that box, never to one without them."""
    return _paths(task, tree, home) == (False, True)
def _paths(task, tree, home):
    """(needs this host, relies on the box's same paths)."""
    body = task.get("brief") or ""
    if REF_READS.search(body) and not _REF_GLOB_CARRY.search(body): return True, False
    if HOST_SAID.search(body) or (not _run.base(str(task.get("id") or "")).startswith("rv") and live_file_named(task.get("cwd") or "", body)): return True, False
    read_only = read_only_job(task.get("id"))
    try: home = pathlib.Path(home or pathlib.Path.home()).expanduser().resolve()
    except OSError: return False, False
    same = False
    top = (tree[0] if tree else "") or (_run.git(task.get("cwd") or "", "rev-parse", "--show-toplevel") if task.get("cwd") else "")
    for orig, p in named_paths(task.get("brief")):
        if not p.is_relative_to(home) or not p.exists(): continue
        if p.is_file() and top and _run.git(top, "ls-files", "--error-unmatch", "--", str(p)): continue
        if box_ships_report(p, orig) or (read_only and box_ships_file(p, orig)): continue
        if orig == p and mirror.holds(_run.sandbox_ssh, p, top, body, home): same = True; continue
        return True, False
    return False, same
