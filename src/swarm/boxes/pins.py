"""Which briefs may run off this host: what a brief names that only this host holds, the files and done reports a box may be sent, and why a pin stays. The runner module arrives through configure()."""
import functools, os, pathlib, re, time
from swarm.core import settings
from swarm.core.brief import allowed_text, without_retry_note
from . import mirror
_run = None
def configure(run_module=None):
    global _run
    if run_module is None: return
    _run = run_module
    _shippable.clear(); _needs.clear(); _gstate.clear(); live_file_named.cache_clear()
PATH_END = ".,:;?!”’"
HOME_PATH = re.compile(r"(?:~|/)[^\s'\"`<>|;,()\[\]]+")
_HOST_TOOL_WORDS = r"systemctl|journalctl|tmux|localhost|127\.0\.0\.1|git (?:push|merge|fetch|pull)|(?:push|fetch|pull)\s+(?:to\s+|from\s+)?origin\b|gh (?:pr|api|run)|merge into|you own landing|swarm (?:add|status|pulse|drop|deploy|restart|train)"
def _host_tools():
    names = {"crss", pathlib.Path(settings.session_cli()).name} - {""}
    extra = "".join(f"|{re.escape(n)} [a-z]+" for n in sorted(names))
    return re.compile(rf"(?i)(?<![\w/.-])({_HOST_TOOL_WORDS}{extra})\b|(\$HOME)\b")
BRANCH_MERGE = re.compile(r"(?i)\bgit\s+merge\s+(?:(?:--no-edit|--ff-only)\s+)?(?:lane|held|wt)/[A-Za-z0-9._/-]+")
HOST_WORDS = re.compile(r"(?i)\b(?:on this host|on this server|this machine)\b")
PRIVACY_HEADER = re.compile(r"(?im)^privacy:\s*private\b")
def host_tool_hit(body):
    """First host-only tool in the brief: a branch merge a box can do itself is not one."""
    return _host_tools().search(BRANCH_MERGE.sub("", body or ""))
SCAN_ID = re.compile(r"(?:hunt|sec)-.+-(?:[rt]\d+|\d{8})(?:-|$)")   # the scans the swarm queues itself
def kind_prefix(tid, kind):
    """The id starts with a prefix the config gives this kind of work (brief.kind_prefixes)."""
    return str(tid or "").startswith(tuple(settings.get("brief.kind_prefixes").get(kind) or ()))
def _secret_path():
    names = {"priv_reports", pathlib.Path(str(settings.get("site.priv_reports") or "")).name} - {"", ".", ".."}
    priv = "|".join(re.escape(n) for n in sorted(names))
    return re.compile(r"(?i)(^|/)([^/]*secret[^/]*|private|" + priv + r"|auth\.json|(?!\.sessions/|\.claude/(?:worktrees|skills)/)\.[^/]+|[^/]*(credential|cookie|wallet|token)[^/]*|[^/]*\.(pem|key|env)|[^/]*\.env\.[^/]*)(/|$)")
SECRET_TEXT = re.compile(r"(?i)\b(glpat-|npm_[a-z0-9]{20}|_authToken|machine\s+\S+\s+login|bearer\s+[\w.-]{12})|\bpassword\s+\S|(passw(or)?d|passphrase|pwd|_pass|secret|api[_-]?key|access[_-]?key|private[_-]?key|token(?!s))\w{0,40}[\x22'`]?(\s{0,9}:\s{0,9}\w{1,20})?\s{0,9}[:=]\s{0,9}[\x22']?[^\s\x22',]{6}")
SHIP_MAX = 500_000; _shippable, _HB, _gstate, _needs = {}, {}, {}, {}
def _git_state(cwd):
    """(HEAD, ref, index, packed-refs) file stats: changes on commit, checkout or stage, without a subprocess."""
    try:
        d = pathlib.Path(os.path.abspath(str(cwd or "/"))); g = d / ".git"
        while not g.exists() and d != d.parent: d = d.parent; g = d / ".git"
        if g.is_file(): g = pathlib.Path(os.path.abspath(str(d / g.read_text(errors="replace").split(":", 1)[1].strip())))
        h = (g / "HEAD").read_text(errors="replace").strip(); p = [g / "HEAD"] + ([g / h.split(":", 1)[1].strip()] if h.startswith("ref:") else []) + [g / "index", g / "packed-refs"]
        return tuple((x.stat().st_mtime_ns, x.stat().st_size) if x.exists() else None for x in p)
    except (OSError, IndexError): return ()
def box_ships_file(p, orig=None):
    try:
        if (orig or p).is_symlink() or not p.is_file(): return False
        st = p.stat(); key = (str(p), st.st_mtime_ns, st.st_size)
        if key in _shippable: return _shippable[key]
        try: text = p.read_text(encoding="utf-8") if st.st_size <= SHIP_MAX and not _secret_path().search(str(p)) else None
        except UnicodeDecodeError: text = None
        ok = text is not None and _run.scrub(text) == text and not _run.routing.privacy_unsafe(text) and not SECRET_TEXT.search(text)
        if len(_shippable) > 5000: _shippable.clear()
        _shippable[key] = ok; return ok
    except OSError: return False
def read_only_job(tid):
    """A review or a scan: it looks and changes nothing."""
    tid = str(tid or ""); return bool(tid.startswith("rv") or SCAN_ID.match(tid) or kind_prefix(tid, "read_only"))
def output_outside(cwd, opts):
    """True when output: is an absolute path outside the brief's repo: only this host writes there."""
    out = os.path.expanduser((opts or {}).get("output") or "")
    if not out or not os.path.isabs(out): return False
    try: return not pathlib.Path(out).resolve().is_relative_to(pathlib.Path(_run.git(cwd, "rev-parse", "--show-toplevel") or cwd).resolve())
    except (OSError, ValueError): return True
def host_need(tid, cwd, body, opts, lane=None):
    body = without_retry_note(body or "")
    a37 = bool(getattr(_run, "sandbox_a37", None) and _run.sandbox_a37.key())
    key, now = (tid, hash(body), cwd, opts.get("host_why"), opts.get("session"), opts.get("privacy"), lane, a37), time.time()
    if key in _needs and now - _needs[key][1] <= 300: return _needs[key][0]
    if len(_needs) > 2000: _needs.clear()
    why = opts.get("host_why") or ""
    if not why:
        if opts.get("session"): why = "crss session"
        elif _run.base(str(tid or "")).startswith("landhost-"): why = "land job"
        elif HOST_WORDS.search(body or ""): why = "says this host"
        elif not _run.git(cwd, "rev-parse", "--show-toplevel"): why = "no git tree"
        elif m := host_tool_hit(body): why = f"uses {m[1] or m[2]}"
        elif live := live_file_named(cwd, body, True): why = live
        elif host_file_brief({"id": tid, "cwd": cwd, "brief": body, "opts": opts}): why = "names a host path"
        elif output_outside(cwd, opts): why = "writes a host path"
        else:
            home = pathlib.Path.home().resolve(); top = pathlib.Path(_run.git(cwd, "rev-parse", "--show-toplevel") or cwd).resolve()
            for orig, p in named_paths(allowed_text(pin_text(body))):
                if p == top or top in p.parents: continue
                if (p.is_relative_to(home) and not p.exists() and not write_ok(p, home, top, read_only_job(tid))) or (not p.is_relative_to(home) and p.exists() and p != pathlib.Path("/tmp") and p.parts[1:2] not in (("usr",), ("bin",), ("dev",))):
                    why = "writes a host path" if p.is_relative_to(home) else "names a host path"; break
        if not why and (opts.get("privacy") == "private" or PRIVACY_HEADER.search(body or "") or _run.brief_private(body or "", opts, tid)): why = "private brief"
        elif not why and not _run.sandbox_ssh.allowed(cwd): why = "repo denied on box"
        can_box = True
        bb = getattr(_run, "box_block_reason", None)
        if bb and lane:
            try: can_box = not bb(lane)
            except Exception: can_box = True
        if lane and mirror.lane_may(lane) and can_box and (a37 or _run.sandbox_ssh.allowed(cwd)):
            if why == "private brief": why = ""
            elif why == "repo denied on box" and a37: why = ""
    _needs[key] = (why, now); return why
LIVE_NOTICE = re.compile(r"(?im)^[^\n]*\bLive data is under\b[^\n]*\bread[- ]only\b[^\n]*$")
def pin_text(body):
    """Brief text for pin checks: a read-only live-data notice does not pin a file the rest of the brief never asks for."""
    text = body or ""
    notices = LIVE_NOTICE.findall(text)
    if not notices: return text
    rest = LIVE_NOTICE.sub("", text)
    keep = []
    for line in notices:
        for w in re.findall(r"(?:~|/)?[\w./~-]*\.[A-Za-z0-9]+", line):
            stem = pathlib.Path(w).name.split(".")[0]
            if w in rest or (stem and re.search(rf"(?i)(?<![\w]){re.escape(stem)}(?![\w])", rest)): keep.append(w)
    return rest + ("\n" + " ".join(keep) if keep else "")
def named_mentions(text):
    for raw in HOME_PATH.findall(text or ""):
        r = raw.rstrip(PATH_END)
        orig = pathlib.Path(os.path.expanduser(r))
        try:
            if orig.is_absolute() and orig != pathlib.Path("/"): yield orig, orig.resolve(), r
        except (OSError, RuntimeError): continue
def named_paths(text):
    for orig, p, _ in named_mentions(text): yield orig, p
def box_ships_report(p, orig=None):
    try:
        if (orig or p).is_symlink() or p.suffix != ".md" or not p.is_file(): return False
        top = _run.git(p.parent, "rev-parse", "--show-toplevel")
        return bool(top) and pathlib.Path(top).resolve() / "done" == p.parent
    except OSError: return False
_NEGATED = re.compile(r"(?i)(?:\b(?:never|not|no|without|avoid|skip|instead of|rather than)\b|\b(?:don'?t|do not)\s+(?:run|execute|use|need|bother)\b)(?:(?!\b(?:skip|forget|neglect|omit|fail|stop|only)\b)[^,.;\n]){0,32}$")
_NOT_NEEDED = re.compile(r"(?i)^[^.;\n]{0,24}\b(?:is|are|should)\s+(?:not|never)\b|^\s*(?:is|are)?\s*(?:not|never)\s+(?:needed|required|necessary)\b")
_DOUBLE_NEG = re.compile(r"(?i)\b(?:not|never|no|don'?t|do not)\s+(?:just\s+)?$")
def _negated(text, pos):
    before = re.split(r"[.;\n!?]", text[:pos])[-1][-48:]
    if m := _NEGATED.search(before):
        if not (re.match(r"(?i)(?:skip|avoid)\b", m.group(0)) and _DOUBLE_NEG.search(before[:m.start()])): return True
    return bool(_NOT_NEEDED.search(re.split(r"[.;\n!?]", text[pos:])[0][:48]))
WRITE_MENTION = re.compile(r"(?i)\b(?:writ(?:e|es|ing|ten)|append(?:s|ed|ing)?|add(?:s|ed|ing)?|updat(?:e|es|ed|ing)|sav(?:e|es|ed|ing)|edit(?:s|ed|ing)?|mov(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|remov(?:e|es|ed|ing)|creat(?:e|es|ed|ing)|touch(?:es|ed|ing)?|overwrit(?:e|es|ten|ing)|rewrit(?:e|es|ten|ing)|renam(?:e|es|ed|ing)|drop(?:s|ped|ping)?|put(?:s|ting)?|modif(?:y|ies|ied|ying)|chang(?:e|es|ed|ing)|cop(?:y|ies|ied|ying)|cp|tee)\b")
_READ_ONLY = re.compile(r"(?i)\bread[- ]?only\b")
_READ_AFTER = re.compile(r"(?i)^\s*(?:to|for)\s+(?:a\s+)?(?:read|reading|read[- ]?only|reference|inspection|viewing)\b")
_NOT_RO = re.compile(r"(?i)(?:\b(?:not|never|no)\s+(?:a\s+)?|\bnon-|n['’]t\s+)$")
def _says_read_only(text):
    return any(not _NOT_RO.search(text[:m.start()]) for m in _READ_ONLY.finditer(text or ""))
def _writes(line, m):
    if _negated(line, m.start()): return False
    clause = re.split(r"[.;\n!?]", line[:m.start()])[-1][-32:]
    after = re.split(r"[.;\n!?]", line[m.end():])[0][:40]
    if _says_read_only(clause) or _READ_AFTER.match(after) or re.match(r"(?i)^\s*(?:is|are)\s+read[- ]?only\b", after): return False
    return True
def reads_only(text, raw, p):
    """Every line that names the file only reads it: a real write word on any such line means a copy would lose the work."""
    lines = [l for l in (text or "").splitlines() if raw in l or any(q == p for _, q, _ in named_mentions(l))]
    return bool(lines) and not any(_writes(l, m) for l in lines for m in WRITE_MENTION.finditer(l))
def box_denied(p):
    """The box deny list against this file's path and, inside a git repo, its common dir and origin url."""
    try: return _run.sandbox_ssh.denied(p)
    except AttributeError: return True   # no ssh backend to ask: keep it on this host
def ships_ref(p, orig, text, raw, home, read_only):
    """One rule for what a box may be sent: a done report, or a clean home file every mention of which only reads it, and never a denied path."""
    if box_ships_report(p, orig): return not box_denied(p)
    if not (p.is_relative_to(home) and box_ships_file(p, orig)): return False
    if box_denied(p): return False
    return read_only or reads_only(text, raw, p)
def done_reports_named(text, read_only=False):
    out, seen, home = [], set(), pathlib.Path.home().resolve()
    for orig, p, raw in named_mentions(text):
        if p in seen or not ships_ref(p, orig, text, raw, home, read_only): continue
        seen.add(p); out.append(str(p))
    return out
BOX_REPORTS = "/tmp/swarm-reports"
def box_report(hp):
    return BOX_REPORTS + str(hp)
def _inside_repo(p, home):
    d = p.parent
    while not d.exists() and d != d.parent and d.is_relative_to(home): d = d.parent
    try: return bool(d.exists() and _run.repo_path(str(d), "--show-toplevel"))
    except (OSError, AttributeError): return True
def write_ok(p, home, top, read_only):
    """A new file under the user's home that a box job may write and bring back: not in a repo, not a dot-directory (.sessions aside), a secret or a git dir, not on the deny list."""
    try: rel = p.relative_to(home)
    except ValueError: return False
    parts = rel.parts
    if read_only or not parts or (top and p.is_relative_to(top)) or p.exists(): return False
    if any(x == ".git" or x == "private" or "secret" in x.lower() or (x.startswith(".") and not (i == 0 and x == ".sessions")) for i, x in enumerate(parts)): return False
    if re.search(r"(?i)(credential|cookie|wallet|token|auth\.json|\.(pem|key|env)$|\.env\.)", p.name): return False
    return not box_denied(p) and not _inside_repo(p, home)
def write_targets(task, tree=None, home=None):
    """{resolved path: home-relative path} for each named new home file this non-read-only brief writes; the box writes it under ~ and it comes back."""
    body, cwd = task.get("brief") or "", task.get("cwd") or ""
    try: home = pathlib.Path(home or pathlib.Path.home()).expanduser().resolve()
    except OSError: return {}
    top = (tree[0] if tree else "") or (_run.repo_path(cwd, "--show-toplevel") if cwd else "")
    try: root = pathlib.Path(top).resolve() if top else None
    except OSError: root = None
    ro = read_only_job(task.get("id"))
    out = {}
    for _o, p, _r in named_mentions(allowed_text(pin_text(body))):
        if p in out or not write_ok(p, home, root, ro): continue
        out[p] = str(p.relative_to(home))
    return {str(p): rel for p, rel in out.items()}
def box_brief(text, files, tree="", writes=None):
    """The brief as a box job sees it: its own host worktree path becomes `.` (the box checkout), since that path can point into a nested folder there; shipped files get their box path; a new output file is named under ~."""
    writes = writes or {}
    if tree: text = re.sub(re.escape(str(tree)) + r"(?![\w-])", ".", text or "")
    def sub(m):
        raw = m[0].rstrip(PATH_END)
        try: p = str(pathlib.Path(os.path.expanduser(raw)).resolve())
        except (OSError, RuntimeError): return m[0]
        if p in writes: return "~/" + writes[p] + m[0][len(raw):]
        return box_report(p) + m[0][len(raw):] if p in files else m[0]
    return HOME_PATH.sub(sub, text or "") if files or writes else text
HOST_SAID = re.compile(r"(?im)(?:^|[.;:]\s+)where:\s*host\b")
REF_READS = re.compile(r"(?i)(?<![\w/.-])(git (?:for-each-ref|show-ref|ls-remote)|git branch\b(?![ ](?:\w|--show-current\b))|git tag\b(?![ ]\w)|rev-list --all|git log --all|git stash list)\b")
_REF_GLOB_CARRY = re.compile(r"refs/heads/[\w./-]*\*")
_CODE_USE = r"""(?i)\bsame(?::[^\n]*?)? NAME (?:lines|text)\b|\bsame (?:state )?keys in NAME|\b(?:nor|never reach) (?:[\w ./-]+, )*NAME|\bdirect [`"]*NAME|NAME[`"]* (?:readers?|writers?|parsers?|parsing|literals?)\b|\bhardcode[sd]? (?:[`"]*[\w.]+[`"]*,? (?:or |and )?)*?[`"]*NAME|"NAME"(?=`?(?:,? (?:and |or )?`?"[\w.]+"`?)*,? (?:filename )?(?:literals?|strings)\b)|\b(?:functions?|readers?|writers?|scanners?)\s+(?:scan|read|write|parse)s?\s+(?:the\s+)?NAME\b|\bwhat\s+(?:the\s+)?NAME\s*(?:\([^)]*\)\s*)?(?:records?|holds|stores)\b|\b(?:tell|told|distinguish\w*)\s+apart\s+in\s+(?:the\s+)?NAME\b|\bratchet\s+(?:[\w./-]+\s+\d+\s*->\s*\d+\s*,\s*)*NAME\s+\d+\s*->\s*\d+\b"""   # plainly about code; any other wording needs the file
@functools.lru_cache(maxsize=2048)
def live_file_named(cwd, body, dirs=False):
    text = allowed_text(pin_text(body))
    marks = PATH_END.replace(".", "") + "`'\"()*"
    words = dict.fromkeys(x.lstrip(marks).rstrip(marks + ".").removeprefix("./") for x in text.split())
    def there(w):
        try: return getattr(pathlib.Path(cwd or "/nowhere") / w, "exists" if dirs else "is_file")()
        except OSError: return False
    here = [w for w in words if ("." in w or "/" in w) and not w.startswith(("/", "~", "-", "..", ".git", ".venv")) and len(w) < 200 and there(w) and (dirs or "/" in w or not w.endswith((".tsv", ".db", ".txt", ".json")) or not there("src/swarm/boxes/offload.py") or re.search(rf"(?<!\w){re.escape(w)}(?!\w)", re.sub(_CODE_USE.replace("NAME", re.escape(w)), " ", text)))]
    if not here or not _run.repo_path(cwd, "--show-toplevel"): return ""
    return next((f"names {w}, which git does not hold" for w in here if not _run.git(cwd, "ls-files", "--", w)), "")
live_file_named.cache_clear = lambda _c=live_file_named.cache_clear: (_HB.clear(), _c())
def _at(text, needle, m=None):
    if m is not None: s, pos = m.group(0), m.start()
    else:
        s = str(needle or ""); pos = text.find(s)
        if pos < 0:
            stem = pathlib.Path(s).name.split(".")[0]
            mm = re.search(rf"(?i)(?<![\w]){re.escape(stem)}(?![\w])", text) if stem else None
            if mm: s, pos = mm.group(0), mm.start()
            else: pos = 0
    return {"kind": "", "text": s[:200], "line": text.count("\n", 0, max(0, pos)) + 1}
def _why(kind, text, needle, m=None):
    r = _at(text, needle, m); r["kind"] = kind; return r
def host_pin(task, tree=None, home=None):
    """The reason no box can run this brief: {kind, text, line}, or None. The one rule set behind host_file_brief and host_only."""
    return _paths(task, tree, home)[2]
def host_file_brief(task, tree=None, home=None):
    return host_pin(task, tree, home) is not None
def same_path_brief(task, tree=None, home=None):
    """Runs off this host only because a box holds the same paths: it goes to that box, never to one without them."""
    return _paths(task, tree, home)[:2] == (False, True)
def _paths(task, tree, home):
    """(needs this host, relies on the box's same paths, reason), cached per brief while its repo state is unchanged, at most mirror.TTL_S."""
    cwd, body = task.get("cwd") or "", task.get("brief") or ""
    body = without_retry_note(body)
    task = dict(task, brief=body)
    st = _git_state(cwd)
    if _gstate.get(cwd) != st: _gstate[cwd] = st; live_file_named.cache_clear()
    named = []
    for _o, p, _r in named_mentions(allowed_text(pin_text(body))):
        try: s = p.stat(); named.append((str(p), s.st_mtime_ns, s.st_size))
        except OSError: named.append((str(p), 0, 0))
    key = (task.get("id"), cwd, body, (task.get("opts") or {}).get("privacy"), tree, home, st, tuple(named), int(time.time() // mirror.TTL_S), id(mirror.manifest), id(mirror.holds))   # the box's own file list changes without this host seeing it
    if key in _HB: return _HB[key]
    val = _paths_uncached(task, tree, home)
    if val[:2] == (False, True) and (not _run.sandbox_ssh.allowed(tree[1] if tree else cwd) or _run.brief_private(body, task.get("opts"), task.get("id", ""))):
        kind = "repo denied on box" if not _run.sandbox_ssh.allowed(tree[1] if tree else cwd) else "private brief"
        val = (True, False, _why(kind, body, tree[1] if tree and kind == "repo denied on box" else "privacy: private"))   # the one box with these paths may not run it: only this host can
    if len(_HB) > 2000: _HB.clear()
    _HB[key] = val; return val
def _paths_uncached(task, tree, home):
    body = task.get("brief") or ""
    if (m := REF_READS.search(body)) and not _REF_GLOB_CARRY.search(body): return True, False, _why("brief reads all refs", body, "", m)
    if m := HOST_SAID.search(body): return True, False, _why("brief says where: host", body, "", m)
    if not _run.base(str(task.get("id") or "")).startswith("rv") and (hit := live_file_named(task.get("cwd") or "", body)):
        w = re.sub(r"^names (.*), which git does not hold$", r"\1", hit)
        return True, False, _why("brief names a live file", body, w)
    read_only = read_only_job(task.get("id"))
    try: home = pathlib.Path(home or pathlib.Path.home()).expanduser().resolve()
    except OSError: return False, False, None
    same = False
    top = (tree[0] if tree else "") or (_run.repo_path(task.get("cwd") or "", "--show-toplevel") if task.get("cwd") else "")
    try: root = pathlib.Path(top).resolve() if top else None
    except OSError: root = None
    for orig, p, raw in named_mentions(allowed_text(pin_text(body))):
        if not p.is_relative_to(home) or not p.exists(): continue
        if p.is_file() and top and _run.git(top, "ls-files", "--error-unmatch", "--", str(p)): continue
        if ships_ref(p, orig, body, raw, home, read_only): continue
        if orig == p and root and p == root and root != home and mirror.manifest(_run.sandbox_ssh): same = True; continue
        if orig == p and mirror.holds(_run.sandbox_ssh, p, top, body, home): same = True; continue
        return True, False, _why("brief names host path", body, raw)
    return False, same, None
