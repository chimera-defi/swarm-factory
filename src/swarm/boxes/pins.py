"""Which briefs may run off this host: what a brief names that only this host holds, the files and done reports a box may be sent, and why a pin stays. The runner module arrives through configure()."""
import functools, glob, os, pathlib, re, tempfile, time
from swarm.core import settings
from swarm.core.brief import allowed_text, parse_headers, without_retry_note
from . import mirror
_run = None
def configure(run_module=None):
    global _run
    if run_module is None: return
    _run = run_module
    _shippable.clear(); _needs.clear(); _gstate.clear(); _ls.clear(); live_file_named.cache_clear()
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
def _unnegated(rx, text):
    """First match the brief does not forbid ('do not run swarm status' asks for no host tool)."""
    return next((m for m in rx.finditer(text or "") if not _negated(text, m.start())), None)
def host_tool_hit(body):
    """First host-only tool the brief asks for: a branch merge a box can do itself is not one, and a negated mention asks for none."""
    return _unnegated(_host_tools(), BRANCH_MERGE.sub(lambda m: "\n" * m.group(0).count("\n"), body or ""))
SCAN_ID = re.compile(r"(?:hunt|sec)-.+-(?:[rt]\d+|\d{8})(?:-|$)")   # the scans the swarm queues itself
def kind_prefix(tid, kind):
    """The id starts with a prefix the config gives this kind of work (brief.kind_prefixes)."""
    return str(tid or "").startswith(tuple(settings.get("brief.kind_prefixes").get(kind) or ()))
def _secret_path():
    names = {"priv_reports", pathlib.Path(str(settings.get("site.priv_reports") or "")).name} - {"", ".", ".."}
    priv = "|".join(re.escape(n) for n in sorted(names))
    return re.compile(r"(?i)(^|/)([^/]*secret[^/]*|private|" + priv + r"|auth\.json|(?!\.sessions/|\.claude/(?:worktrees|skills)/|\.local/state/)\.[^/]+|[^/]*(credential|cookie|wallet|token)[^/]*|[^/]*\.(pem|key|env)|[^/]*\.env\.[^/]*)(/|$)")
SECRET_TEXT = re.compile(r"(?i)\b(glpat-|npm_[a-z0-9]{20}|_authToken|machine\s+\S+\s+login|bearer\s+[\w.-]{12})|\bpassword\s+\S|(passw(or)?d|passphrase|pwd|_pass|secret|api[_-]?key|access[_-]?key|private[_-]?key|token(?!s))\w{0,40}[\x22'`]?(\s{0,9}:\s{0,9}\w{1,20})?\s{0,9}[:=]\s{0,9}[\x22']?[^\s\x22',]{6}")
SHIP_MAX = 500_000; SHIP_JOB_MAX = 500_000; _shippable, _HB, _gstate, _needs, _ls = {}, {}, {}, {}, {}
_HB_ANY = {}   # _HB without the lane: the walk itself does not depend on it
def _git_state(cwd):
    """(HEAD, ref, index, packed-refs) file stats: changes on commit, checkout or stage, without a subprocess."""
    try:
        d = pathlib.Path(os.path.abspath(str(cwd or "/"))); g = d / ".git"
        while not g.exists() and d != d.parent: d = d.parent; g = d / ".git"
        if g.is_file(): g = pathlib.Path(os.path.abspath(str(d / g.read_text(errors="replace").split(":", 1)[1].strip())))
        h = (g / "HEAD").read_text(errors="replace").strip(); p = [g / "HEAD"] + ([g / h.split(":", 1)[1].strip()] if h.startswith("ref:") else []) + [g / "index", g / "packed-refs"]
        return tuple((x.stat().st_mtime_ns, x.stat().st_size) if x.exists() else None for x in p)
    except (OSError, IndexError): return ()
def _ls_files(cwd, *args):
    """git ls-files, answered once per index state: one queue pass asks it for every word of every brief."""
    st = _git_state(cwd)
    key = (str(cwd), st, args)
    if st and key in _ls:
        try: return _ls[key]
        except KeyError: pass   # cleared by another thread between the check and the read
    out = _run.git(cwd, "ls-files", *args)
    if st and out is not None:
        if len(_ls) > 8000: _ls.clear()
        _ls[key] = out
    return out
def _via_symlink(path):
    """True when path or any directory on the way to it is a symlink."""
    try:
        q = pathlib.Path(os.path.abspath(str(path)))
        while True:
            if q.is_symlink(): return True
            if q == q.parent: return False
            q = q.parent
    except (OSError, RuntimeError): return True

def box_ships_file(p, orig=None):
    try:
        if _via_symlink(orig or p) or not p.is_file(): return False
        st = p.stat(); key = (str(p), st.st_mtime_ns, st.st_size)
        if key in _shippable: return _shippable[key]
        try: text = p.read_text(encoding="utf-8") if st.st_size <= SHIP_MAX and not _secret_path().search(str(p)) else None
        except (UnicodeDecodeError, OSError): text = None
        if text is not None and "\x00" in text: text = None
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
def _need_reason(r):
    """The short host_need label for a host_pin reason."""
    if not r: return ""
    k = r.get("kind") or ""
    if k == "brief names host path": return "names a host path"
    return k

def host_need(tid, cwd, body, opts, lane=None):
    body = without_retry_note(body or "")
    a37 = bool(getattr(_run, "sandbox_a37", None) and _run.sandbox_a37.key())
    key, now = (tid, hash(body), cwd, opts.get("where"), opts.get("host_why"), opts.get("session"), opts.get("privacy"), opts.get("output"), lane, a37, id(mirror.manifest), mirror.manifest_epoch()), time.time()
    if key in _needs and now - _needs[key][1] <= 300: return _needs[key][0]
    if len(_needs) > 2000: _needs.clear()
    hw = re.search(r"(?im)^host_why:\s*(.*)$", body or "")
    why = opts.get("host_why") or (hw.group(1).strip() if hw else "")
    if not why:
        if opts.get("session"): why = "crss session"
        elif _run.base(str(tid or "")).startswith("landhost-"): why = "land job"
        elif _unnegated(HOST_WORDS, body): why = "says this host"
        elif m := host_tool_hit(body): why = f"uses {m[1] or m[2]}"
        else:
            r = host_pin({"id": tid, "cwd": cwd, "brief": body, "opts": opts}, None, None, lane)
            if r: why = _need_reason(r)
        has_tree = bool(_run.repo_path(cwd, "--show-toplevel")) if cwd else False
        if not why and not has_tree and opts.get("where") == "host": why = "no git tree"
        if not why and (opts.get("privacy") == "private" or PRIVACY_HEADER.search(body or "") or _run.brief_private(body or "", opts, tid)): why = "private brief"
        elif not why and has_tree and not _run.sandbox_ssh.allowed(cwd): why = "repo denied on box"
        can_box = True
        bb = getattr(_run, "box_block_reason", None)
        if bb and lane:
            try: can_box = not bb(lane)
            except Exception: can_box = True
        if lane and mirror.lane_may(lane) and can_box and (a37 or not has_tree or _run.sandbox_ssh.allowed(cwd)):
            if why == "private brief" and (_run.brief_private(body, opts, tid) or parse_headers(body)[0].get("privacy") == "private"): why = ""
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
        if any(c in r for c in "*?[]"): continue
        orig = pathlib.Path(os.path.expanduser(r))
        try:
            if orig.is_absolute() and orig != pathlib.Path("/"): yield orig, orig.resolve(), r
        except (OSError, RuntimeError): continue


def mention_unread(text, raw):
    """Every mention of this path sits under a read prohibition: a box never needs a file the brief says not to read."""
    occ = list(re.finditer(re.escape(raw), text or ""))
    if not occ: return False
    rx = re.compile(r"(?i)\b(?:never|not|no|without|avoid|skip|don'?t|do not)\s+(?:[\w'-]+\s+){0,3}?(?:read|touch|open|access|consult|scan|survey|look)\b")
    for m in occ:
        before = re.split(r"[.;\n!?]", text[:m.start()])[-1][-60:]
        if not rx.search(before): return False
    return True
def box_ships_report(p, orig=None):
    try:
        if _via_symlink(orig or p) or p.suffix != ".md" or not p.is_file(): return False
        top = _run.git(p.parent, "rev-parse", "--show-toplevel")
        return bool(top) and pathlib.Path(top).resolve() / "done" == p.parent
    except OSError: return False
_NEGATED = re.compile(r"(?i)(?:\b(?:never|not|no|without|avoid|skip|instead of|rather than)\b|\b(?:don'?t|do not)\s+(?:run|execute|use|need|bother)\b)(?:(?!\b(?:skip|forget|neglect|omit|fail|stop|only|avoid|skipping|forgetting|neglecting|omitting|failing|stopping|avoiding|just|doubt|question|fear|worry|mind|certainly)\b)[^,.;\n]){0,32}$")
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
def _clause(line, pos):
    left = max(line.rfind(x, 0, pos) for x in ".;\n!?") + 1
    right = min((x for x in (line.find(c, pos) for c in ".;\n!?") if x >= 0), default=len(line))
    return left, right
def _write_noun_or_command(line, m, raw=""):
    """A word WRITE_MENTION knows as prose or a command name, not as an edit of a file: 'swarm add ETA', 'rejected on add', 'the save path'."""
    word, before, after = m.group(0).lower(), line[:m.start()].rstrip(), line[m.end():].lstrip()
    if word.startswith(("add", "drop")) and (re.search(r"(?i)(?:\bswarm|\bgit)\s*$", before) or (not word.endswith("ing") and re.search(r"(?i)\b(?:at|on|during|before|after)\s*$", before))): return True
    if word.startswith("sav") and re.match(r"(?i)path\b", after):
        return not raw or not any(s.start() >= m.end() for s in re.finditer(re.escape(raw), line))
    return False
def _write_reaches(line, m, raw):
    """The write word's object is this file: the file after it in the same clause, or an earlier file named by 'it'/'in place'."""
    spans = list(re.finditer(rf"(?<![\w.-]){re.escape(raw)}(?![\w-])(?!\.[\w-])", line))
    if not spans: return raw not in line
    _left, right = _clause(line, m.start())
    for s in spans:
        if m.end() <= s.start() < right and s.start() - m.end() <= 120: return True
        if s.end() <= m.start():
            between = line[s.end():m.start()]
            if re.search(r"(?i)(?:\b(?:is|are|was|were|be|been|being|gets?|must|should|needs?)\s+)+\s*$", between): return True
            after = line[m.end():right]
            if re.match(r"(?i)\s*(?:[\w-]+\s+){0,3}?(?:to\s+)?(?:it|there|them|these|those|here|this)\b", after) or re.search(r"(?i)\bin place\b", after): return True
            if re.search(r"(?i)\b(?:is|are)\s+where\b", between) and re.search(r"(?i)\b(?:we|they|it|rows?)\b", after[:12]): return True
            if re.sub(r"(?i)[\w-]", "", between).strip(" \t") in (";", ":", "; ", ": ") and not re.search(r"(?i)\w", between): return True
    return False
def _writes(line, m, raw):
    if _negated(line, m.start()): return False
    clause = re.split(r"[.;\n!?]", line[:m.start()])[-1][-32:]
    after = re.split(r"[.;\n!?]", line[m.end():])[0][:40]
    if _says_read_only(clause) or _READ_AFTER.match(after) or re.match(r"(?i)^\s*(?:is|are)\s+read[- ]?only\b", after): return False
    if m.group(0).lower().startswith("touch"): return True
    return not _write_noun_or_command(line, m, raw) and _write_reaches(line, m, raw)
def reads_only(text, raw, p):
    """Every line that names the file only reads it: a write word whose object is that file on any such line means a copy would lose the work."""
    lines = [l for l in (text or "").splitlines() if raw in l or any(q == p for _, q, _ in named_mentions(l))]
    return bool(lines) and not any(_writes(l, m, raw) for l in lines for m in WRITE_MENTION.finditer(l))
def brief_writes(text, raw, p):
    """Some line names the file to change it: a write word whose object is that file."""
    lines = [l for l in (text or "").splitlines() if raw in l or any(q == p for _, q, _ in named_mentions(l))]
    return any(_writes(l, m, raw) for l in lines for m in WRITE_MENTION.finditer(l))
_READ_NEED = re.compile(r"(?i)\b(?:read|check|survey|scan|review|open|use|view|consult|cat|inspect|look)\b")
def brief_reads(text, raw, p):
    """Some clause that names the file reads it."""
    for l in (text or "").splitlines():
        hits = [raw] if raw in l else []
        hits += [q for q in {str(x) for _, x, _ in named_mentions(l)} if q == p]
        if not hits: continue
        for seg in re.split(r"[;\n!?]", l):
            for h in hits:
                i = seg.find(h)
                if i < 0: continue
                w = seg[max(0, i - 40):i + len(h) + 40]
                if _READ_NEED.search(w): return True
    return False
def _output_is(opts, p, cwd=""):
    try:
        raw = (opts or {}).get("output")
        if not raw: return False
        q = pathlib.Path(raw) if os.path.isabs(raw) else pathlib.Path(cwd or ".") / raw
        return q.resolve() == p
    except (OSError, RuntimeError): return False
def box_denied(p):
    """The box deny list against this file's path and, inside a git repo, its common dir and origin url."""
    try: return _run.sandbox_ssh.denied(p)
    except AttributeError: return True   # no ssh backend to ask: keep it on this host
def _system_path(p, home):
    """An outside-home mention every box has or nobody needs: not a file to carry, not a pin."""
    return not p.is_relative_to(home) and (p in (pathlib.Path("/"), pathlib.Path("/tmp")) or p.parts[1:2] in (("usr",), ("bin",), ("dev",), ("etc",)))
def _in_bounds(p, home, cwd):
    """A box may be sent only files under home or under the brief's own cwd (never a cwd that is / or holds home)."""
    if p.is_relative_to(home): return True
    if not cwd: return False
    try: c = pathlib.Path(cwd).resolve()
    except (OSError, RuntimeError): return False
    return not home.is_relative_to(c) and p.is_relative_to(c)
def ships_ref(p, orig, text, raw, home, read_only, cwd=""):
    """One rule for what a box may be sent: a done report, or a clean small text file every mention of which only reads it, never a denied path."""
    if not _in_bounds(p, home, cwd): return False
    if box_ships_report(p, orig): return not box_denied(p)
    if not box_ships_file(p, orig): return False
    if box_denied(p): return False
    return read_only or reads_only(text, raw, p)
def ship_over(paths):
    """True when these files are too big, or unreadable, to all go with one job: it then stays on this host, never runs without some."""
    total = 0
    for hp in paths:
        try: total += pathlib.Path(hp).stat().st_size
        except OSError: return True
    return total > SHIP_JOB_MAX
def done_reports_named(text, read_only=False, cwd=None, home=None):
    out, seen = [], set()
    try: home = pathlib.Path(home or pathlib.Path.home()).expanduser().resolve()
    except OSError: return []
    def add(orig, p, raw):
        if p in seen or not ships_ref(p, orig, text, raw, home, read_only, cwd): return False
        seen.add(p); out.append(str(p)); return True
    for orig, p, raw in named_mentions(text): add(orig, p, raw)
    if cwd:
        try: top = _run.repo_path(cwd, "--show-toplevel") or ""
        except Exception: top = ""
        for w in _live_words(cwd, text, True):
            try: orig = pathlib.Path(cwd) / w; p = orig.resolve()
            except OSError: continue
            if not p.is_file(): continue
            if top and _ls_files(cwd, "--", w): continue
            add(orig, p, w)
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
    """{resolved path: home-relative path} for each named new home output file this brief writes; the box writes it under ~ and it comes back."""
    body, cwd = task.get("brief") or "", task.get("cwd") or ""
    try: home = pathlib.Path(home or pathlib.Path.home()).expanduser().resolve()
    except OSError: return {}
    top = (tree[0] if tree else "") or (_run.repo_path(cwd, "--show-toplevel") if cwd else "")
    try: root = pathlib.Path(top).resolve() if top else None
    except OSError: root = None
    ro = read_only_job(task.get("id"))
    ro_write = ro and bool(_run.repo_path(cwd, "--show-toplevel") if cwd else top)
    out = {}
    for _o, p, _r in named_mentions(allowed_text(pin_text(body))):
        if p in out or not write_ok(p, home, root, ro_write): continue
        out[p] = str(p.relative_to(home))
    op = (task.get("opts") or {}).get("output")
    if op:
        raw = os.path.expanduser(str(op))
        try: p = (pathlib.Path(raw) if os.path.isabs(raw) else pathlib.Path(cwd) / raw).resolve()
        except OSError: p = None
        if p and p not in out and (not root or not p.is_relative_to(root)) and write_ok(p, home, root, ro_write):
            out[p] = str(p.relative_to(home))
    return {str(p): rel for p, rel in out.items()}
def box_brief(text, files, tree="", writes=None, cwd="", home=None):
    """The brief as a box job sees it: its own host worktree path becomes `.` (the box checkout), since that path can point into a nested folder there; shipped files get their box path; a new output file is named under ~; any other path under a host home (this account's, or root's, which root-side steps name) is named under ~ too, since no box job user can read it."""
    writes = writes or {}; files = list(files or []); fileset = set(files)
    t = str(tree).rstrip("/") if tree else ""
    homes = []
    def _add(hh):
        if hh and hh != "/" and hh not in homes: homes.append(hh)
    if home:
        try: _add(str(pathlib.Path(home).expanduser().resolve()).rstrip("/"))
        except (OSError, RuntimeError): pass
    try: _add(str(pathlib.Path.home().expanduser().resolve()).rstrip("/"))
    except (OSError, RuntimeError): pass
    for rh in ("/root",):
        try:
            import pwd as _pwd
            rh = _pwd.getpwuid(0).pw_dir or rh
        except (ImportError, KeyError, OSError): pass
        _add(os.path.abspath(rh).rstrip("/"))
    def sub(m):
        raw = m.group(0).rstrip(PATH_END); suffix = m.group(0)[len(raw):]
        try: p = str(pathlib.Path(os.path.expanduser(raw)).resolve())
        except (OSError, RuntimeError): return m.group(0)
        if p in writes: return "~/" + writes[p] + suffix
        if p in fileset: return box_report(p) + suffix
        if t and (p == t or p.startswith(t + "/")): return "." + p[len(t):] + suffix
        for hh in homes:
            if p == hh: return "~" + suffix
            if p.startswith(hh + "/"): return "~" + p[len(hh):] + suffix
        return m.group(0)
    out = HOME_PATH.sub(sub, text or "")
    base = cwd or tree
    if base and (files or writes):
        for hp in [*files, *writes]:
            try: rel = str(pathlib.Path(hp).relative_to(pathlib.Path(base).resolve()))
            except (ValueError, OSError): continue
            if not rel or rel.startswith(".."): continue
            dst = "~/" + writes[hp] if hp in writes else box_report(str(pathlib.Path(hp).resolve()))
            out = re.sub(r"(?<![\w/.-])" + re.escape(rel) + r"(?![\w/.-])", lambda _m, d=dst: d, out)
    return out

HOST_SAID = re.compile(r"(?im)(?:^|[.;:]\s+)where:\s*host\b")
REF_READS = re.compile(r"(?i)(?<![\w/.-])(git (?:for-each-ref|show-ref|ls-remote)|git branch\b(?![ ](?:\w|--show-current\b))|git tag\b(?![ ]\w)|rev-list --all|git log --all|git stash list)\b")
_REF_GLOB_CARRY = re.compile(r"refs/heads/[\w./-]*\*")
_CODE_USE = r"""(?i)\bsame(?::[^\n]*?)? NAME (?:lines|text)\b|\bsame (?:state )?keys in NAME|\b(?:nor|never reach) (?:[\w ./-]+, )*NAME|\bdirect [`"]*NAME|NAME[`"]* (?:readers?|writers?|parsers?|parsing|literals?)\b|\bhardcode[sd]? (?:[`"]*[\w.]+[`"]*,? (?:or |and )?)*?[`"]*NAME|"NAME"(?=`?(?:,? (?:and |or )?`?"[\w.]+"`?)*,? (?:filename )?(?:literals?|strings)\b)|\b(?:functions?|readers?|writers?|scanners?)\s+(?:scan|read|write|parse)s?\s+(?:the\s+)?NAME\b|\bwhat\s+(?:the\s+)?NAME\s*(?:\([^)]*\)\s*)?(?:records?|holds|stores)\b|\b(?:tell|told|distinguish\w*)\s+apart\s+in\s+(?:the\s+)?NAME\b|\bratchet\s+(?:[\w./-]+\s+\d+\s*->\s*\d+\s*,\s*)*NAME\s+\d+\s*->\s*\d+\b"""   # plainly about code; any other wording needs the file
@functools.lru_cache(maxsize=2048)
def _live_words(cwd, body, dirs=False):
    text = allowed_text(pin_text(body))
    marks = PATH_END.replace(".", "") + "`'\"()*"
    words = dict.fromkeys(x.lstrip(marks).rstrip(marks + ".").removeprefix("./") for x in text.split())
    def escapes(w):
        if ".." not in pathlib.PurePosixPath(w).parts: return False
        try:
            base = pathlib.Path(cwd or "/nowhere").resolve()
            return not (base / w).resolve().is_relative_to(base)
        except (OSError, RuntimeError): return True
    for x in text.split():
        if x.startswith("-") and "=" in x:   # --input=data.csv: the value is a file in cwd the box must be sent too
            v = x.split("=", 1)[1].lstrip(marks).rstrip(marks + ".").removeprefix("./")
            if v and not v.startswith(("/", "~", "-", "..")) and not escapes(v): words.setdefault(v, None)
    def there(w):
        try: return getattr(pathlib.Path(cwd or "/nowhere") / w, "exists" if dirs else "is_file")()
        except OSError: return False
    plain = lambda w: "." in w or "/" in w or (pathlib.Path(cwd or "/nowhere") / w).is_file()   # "Makefile" is a file; "queue" or "work" is mostly prose
    here = [w for w in words if w and not w.startswith(("/", "~", "-", "..", ".git", ".venv")) and not escapes(w) and len(w) < 200 and there(w) and plain(w) and (dirs or "/" in w or not w.endswith((".tsv", ".db", ".txt", ".json")) or not there("src/swarm/boxes/offload.py") or re.search(rf"(?<!\w){re.escape(w)}(?!\w)", re.sub(_CODE_USE.replace("NAME", re.escape(w)), " ", text)))]
    return tuple(here)
def _live_globs(cwd, body):
    """(token, matching paths) for glob tokens in the brief that match at least one existing path in cwd or as an absolute path."""
    text = allowed_text(pin_text(body))
    marks = PATH_END.replace(".", "") + "`'\"()"
    out = []
    for x in text.split():
        w = x.lstrip(marks).rstrip(marks + ".*").removeprefix("./")
        if not w or len(w) >= 200 or w.startswith(("-", "~")) or not any(c in w for c in "*?["): continue
        pat = os.path.expanduser(w) if os.path.isabs(w) else str(pathlib.Path(cwd or "/nowhere") / w)
        try: hits = [h for h in glob.glob(pat) if os.path.exists(h)]   # ** is one level here: a whole tree is never walked
        except OSError: continue
        if hits: out.append((w, hits))
    return out

_OUTPUT_HEADERS = ("output", "collect", "scratch", "report")
def _declared_roots(cwd, body, opts):
    """Declared job-output roots: headers and opts entries under cwd, normalised to resolved absolute paths."""
    vals = []
    try: hdrs = parse_headers(body or "")[0] or {}
    except Exception: hdrs = {}
    for src in (hdrs, opts or {}):
        for k in _OUTPUT_HEADERS:
            v = src.get(k)
            if v: vals.extend(re.split(r"[,\s]+", str(v).strip()))
    out = []
    try: base = pathlib.Path(cwd or "/nowhere").resolve()
    except (OSError, RuntimeError): base = None
    for e in vals:
        e = e.strip().strip("`'\"").strip()
        if not e or e.startswith(".."): continue
        w = e[2:] if e.startswith("./") else e
        w = w.split("#")[0].split("?")[0].rstrip("/") or w.rstrip("/")
        try: r = pathlib.Path(os.path.expanduser(w) if os.path.isabs(w) else base / w).resolve()
        except OSError: continue
        if base is not None and (r == base or not r.is_relative_to(base)): continue
        out.append(r)
    return out
def _produced(p, roots):
    try: q = pathlib.Path(p)
    except (OSError, RuntimeError): return False
    return any(r == q or r in q.parents for r in roots)
def _folder_boxable(cwd, w, p, roots, home=None):
    """A folder under cwd a box may be sent: git holds it, or the job itself produces it and nothing live under it stays behind untracked outside the declared roots."""
    if _ls_files(cwd, "--", w): return True
    if not _produced(p, roots): return False
    if home is not None and not _in_bounds(p, home, cwd): return False
    if _secret_path().search(str(p)) or box_denied(p): return False
    tracked = set((_ls_files(cwd, "-z", "--", w) or "").split("\0"))
    live = 0
    try:
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if d != ".git"]
            if any((pathlib.Path(root) / d).is_symlink() for d in dirs): return False
            for f in files:
                live += 1
                if live > 400: return False
                fp = pathlib.Path(root) / f
                rel = os.path.relpath(fp, cwd).replace(os.sep, "/") if cwd else f
                if rel in tracked: continue
                if not _produced(fp, roots) or box_denied(fp) or not box_ships_file(fp, fp): return False
    except OSError: return False
    return True

def live_file_named(cwd, body, dirs=False):
    here = _live_words(cwd, body, dirs)
    if not here or not _run.repo_path(cwd, "--show-toplevel"): return ""
    roots = _declared_roots(cwd, body, {})
    return next((f"names {w}, which git does not hold" for w in here if not _ls_files(cwd, "--", w) and not _produced((pathlib.Path(cwd) / w).resolve(), roots)), "")

live_file_named.cache_clear = lambda _w=_live_words.cache_clear: (_HB.clear(), _HB_ANY.clear(), _w())
def _at(text, needle, m=None):
    if m is not None: s, pos = m.group(0), m.start()
    else:
        s = str(needle or "")
        whole = re.search(rf"(?<![\w/.-]){re.escape(s)}(?![\w/-])", text) if s else None
        pos = whole.start() if whole else text.find(s)
        if pos < 0:
            stem = pathlib.Path(s).name.split(".")[0]
            mm = re.search(rf"(?i)(?<![\w]){re.escape(stem)}(?![\w])", text) if stem else None
            if mm: s, pos = mm.group(0), mm.start()
            else: pos = 0
    return {"kind": "", "text": s[:200], "line": text.count("\n", 0, max(0, pos)) + 1}
def _why(kind, text, needle, m=None):
    r = _at(text, needle, m); r["kind"] = kind; return r
def host_pin(task, tree=None, home=None, lane=None):
    """The reason no box can run this brief: {kind, text, line}, or None. The one rule set behind host_file_brief and host_only."""
    return _paths(task, tree, home, lane)[2]
def host_file_brief(task, tree=None, home=None, lane=None):
    return host_pin(task, tree, home, lane) is not None
def same_path_brief(task, tree=None, home=None, lane=None):
    """Runs off this host only because a box holds the same paths: it goes to that box, never to one without them."""
    return _paths(task, tree, home, lane)[:2] == (False, True)
def _paths(task, tree, home, lane=None):
    """(needs this host, relies on the box's same paths, reason), cached per brief while its repo state is unchanged, at most mirror.TTL_S."""
    cwd, body = task.get("cwd") or "", task.get("brief") or ""
    body = without_retry_note(body)
    task = dict(task, brief=body)
    lane = lane if lane is not None else task.get("lane")
    st = _git_state(cwd)
    if _gstate.get(cwd) != st: _gstate[cwd] = st; live_file_named.cache_clear()
    named = []
    for _o, p, _r in named_mentions(allowed_text(pin_text(body))):
        try: s = p.stat(); named.append((str(p), s.st_mtime_ns, s.st_size))
        except OSError: named.append((str(p), 0, 0))
    key = (task.get("id"), cwd, body, (task.get("opts") or {}).get("privacy"), (task.get("opts") or {}).get("output"), (task.get("opts") or {}).get("host_why"), tree, home, st, tuple(named), int(time.time() // mirror.TTL_S), id(mirror.manifest), id(mirror.holds), mirror.manifest_epoch(), lane)   # the box's own file list changes without this host seeing it
    if key in _HB: return _HB[key]
    shared = key[:-1]   # the files and git answers behind the reason are the same for every lane: one walk serves all of them
    if (val := _HB_ANY.get(shared)) is None:
        val = _paths_uncached(task, tree, home)
        if len(_HB_ANY) > 2000: _HB_ANY.clear()
        _HB_ANY[shared] = val
    top = tree[1] if tree else cwd
    if val[:2] == (False, True) and not _run.sandbox_ssh.allowed(top):
        val = (True, False, _why("repo denied on box", body, top))   # the one box with these paths may not run it: only this host can
    elif val[:2] == (False, True) and _run.brief_private(body, task.get("opts"), task.get("id", "")) and not mirror.lane_may(lane):
        val = (True, False, _why("private brief", body, "privacy: private"))   # a private brief stays on the host unless its lane may read private code
    if len(_HB) > 2000: _HB.clear()
    _HB[key] = val; return val
def _folder_pin(task, cwd, body, home, opts):
    """No git tree: a brief naming only small read-only text files and new output files may go to a box; returns its pin reason or None."""
    allowed = allowed_text(pin_text(body))
    seen, count = set(), 0
    if cwd and box_denied(pathlib.Path(cwd)): return _why("repo denied on box", body, cwd)
    # a folder scan has only the files copied to it: one that asks for this host or its tools stays here
    if str(task.get("id") or "").startswith("landhost-"): return _why("land job", body, "landhost")
    if m := _unnegated(HOST_WORDS, body): return _why("says this host", body, "", m)
    if m := host_tool_hit(body): return _why(f"uses {m[1] or m[2]}", m.string, "", m)   # offsets are in the text with branch merges cut; its line breaks are kept
    def read_file(p, orig, raw, kind):
        nonlocal count
        count += 1
        if p in seen: return None
        seen.add(p)
        return None if ships_ref(p, orig, body, raw, home, False, cwd) else _why(kind, body, raw)
    try: cwd_root = pathlib.Path(cwd).resolve() if cwd else None
    except OSError: cwd_root = None
    if cwd_root:
        seg = r"[^\s/'\"`\[\]<>|]"
        rel_rx = re.compile(rf"(?<![\w/.-])(?:(?:{seg})*/)*\.\.(?:/(?:{seg})*)+")
        spans = [allowed] + [next(g for g in m.groups() if g is not None) for m in re.finditer(r'"([^"\n]+)"|\'([^\'\n]+)\'|`([^`\n]+)`', allowed)]
        spans += [m.group(1) for m in re.finditer(r"\]\(([^)\n]+)\)", allowed)]
        for span in spans:
            cands = []
            for m in rel_rx.finditer(span):
                cands.append(m.group(0))
                tail = span[m.start():].split("\n", 1)[0]
                cands.extend(tail[:x.end()] for x in re.finditer(r"\S+", tail))
            if span is not allowed and ".." in span: cands.append(span)
            for w in cands:
                base = w.rstrip("/") if w.endswith("/") and w.rstrip("/") not in ("..", ".") else w
                variants = []
                for c in (base, base.lstrip("([{<*")):
                    c2 = re.sub(r"(?i)['\u2019]s$|[.,;:!?)\]}<>*]+$", "", c)
                    variants += [c, c2, re.split(r"[#?]", c, 1)[0], re.split(r"[#?]", c2, 1)[0],
                                 re.sub(r":\d+(?::\d+)?$", "", c), re.sub(r":\d+(?::\d+)?$", "", c2)]
                for cand in dict.fromkeys(x for x in variants if x):
                    try: p = (pathlib.Path(cwd) / cand).resolve()
                    except OSError: continue
                    if p.exists() and not p.is_relative_to(cwd_root): return _why("brief names a live file", body, cand)
    for orig, p, raw in named_mentions(allowed):
        if _system_path(p, home) or mention_unread(allowed, raw): continue
        if p.exists():
            r = read_file(p, orig, raw, "brief names host path")
            if r: return r
        elif p.is_relative_to(home):
            count += 1
            if not write_ok(p, home, None, False) and (not read_only_job(task.get("id")) or brief_writes(allowed, raw, p) or brief_reads(allowed, raw, p) or _output_is(opts, p, cwd)): return _why("writes a host path", body, raw)
    tmpd = pathlib.Path(tempfile.gettempdir()).resolve()
    for orig, p, raw in named_mentions(allowed):
        if p.exists() or p.is_relative_to(home) or _system_path(p, home) or mention_unread(allowed, raw): continue
        try: under = p.is_relative_to(tmpd) or str(p).startswith(("/tmp/", "/var/tmp/"))
        except (OSError, RuntimeError): under = False
        if under and not reads_only(allowed, raw, p): return _why("writes a host path", body, raw)   # a box run leaves a temp-dir output behind: it never comes back
    if g := _live_globs(cwd, body): return _why("brief names a live file", body, g[0][0])
    roots = _declared_roots(cwd, body, opts)
    for w in _live_words(cwd, body, True):
        try: orig = pathlib.Path(cwd) / w; p = orig.resolve()
        except OSError: continue
        if not p.is_file(): continue
        if _in_bounds(p, home, cwd) and _produced(p, roots) and not box_denied(p) and box_ships_file(p, orig): continue
        r = read_file(p, orig, w, "brief names a live file")
        if r: return r
    for w in _live_words(cwd, body, True):
        try: p = (pathlib.Path(cwd) / w).resolve()
        except OSError: continue
        if p.is_dir() and p not in seen and not _folder_boxable(cwd, w, p, roots, home):
            return _why("brief names a live file", body, w)
    op = (opts or {}).get("output")
    if op:
        raw = os.path.expanduser(str(op))
        try:
            orig = pathlib.Path(raw) if os.path.isabs(raw) else pathlib.Path(cwd) / raw
            p = orig.resolve()
        except OSError: p = None
        if p:
            count += 1
            if p.exists():
                ok = (_in_bounds(p, home, cwd) and _produced(p, roots) and not box_denied(p)
                      and (box_ships_file(p, orig) if p.is_file() else p.is_dir() and _folder_boxable(cwd, raw, p, roots, home)))
                if not ok: return _why("writes a host path", body, raw)
            elif not write_ok(p, home, None, False): return _why("writes a host path", body, raw)
    return None
def ref_reads_pin(m, task, tree):
    """Keep the pin unless a read-only scan reads local refs the mirrored box holds identically."""
    if not read_only_job(task.get("id")):
        return True
    tool = (m.group(0) if m else "").lower()
    if not tool.startswith(("git for-each-ref", "git show-ref", "git branch", "git log --all", "rev-list --all")): return True
    top = (tree[1] if tree and len(tree) > 1 else "") or task.get("cwd") or ""
    if not top: return True
    try:
        ssh = getattr(_run, "sandbox_ssh", None)
        man = mirror.manifest(ssh) or {}
        home = pathlib.Path.home().resolve()
        try: rel = str(pathlib.Path(top).resolve().relative_to(home))
        except ValueError: return True
        refs = ((man.get("repos") or {}).get(rel) or {}).get("refs") or {}
        if not refs: return True
        out = _run.git(top, "for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads") or ""
        for line in out.splitlines():
            parts = line.split(" ", 1)
            if len(parts) != 2 or refs.get(parts[1]) != parts[0]: return True
        if (_run.git(top, "for-each-ref", "--format=%(refname:short)", "refs/tags") or "").strip(): return True
        if (_run.git(top, "for-each-ref", "--format=%(refname:short)", "refs/stash") or "").strip(): return True
    except Exception: return True
    return False
def _paths_uncached(task, tree, home):
    body = task.get("brief") or ""
    opts = task.get("opts") or {}
    said = re.search(r"(?im)^host_why:[ \t]*(\S.*)?$", body)
    if opts.get("host_why") or (said and said.group(1)): return True, False, _why("host_why", body, str(opts.get("host_why") or ""), said)
    if (m := REF_READS.search(body)) and not _REF_GLOB_CARRY.search(body) and ref_reads_pin(m, task, tree): return True, False, _why("brief reads all refs", body, "", m)
    if m := HOST_SAID.search(body): return True, False, _why("brief says where: host", body, "", m)
    read_only = read_only_job(task.get("id"))
    try: home = pathlib.Path(home or pathlib.Path.home()).expanduser().resolve()
    except OSError: return False, False, None
    cwd = task.get("cwd") or ""
    try: cwd_top = _run.repo_path(cwd, "--show-toplevel") if cwd else ""
    except Exception: cwd_top = ""
    carried = done_reports_named(body, read_only, cwd, home)
    if ship_over(carried): return True, False, _why("named files too big for a box", body, carried[-1])
    if not cwd_top:
        r = _folder_pin(task, cwd, body, home, opts)
        return (True, False, r) if r else (False, False, None)
    same = False
    top = (tree[0] if tree else "") or cwd_top
    try: root = pathlib.Path(top).resolve() if top else None
    except OSError: root = None
    seen = set()
    ro_write = read_only
    roots = _declared_roots(cwd, body, opts)
    for w in _live_words(cwd, body, True):
        try: orig = pathlib.Path(cwd) / w; p = orig.resolve()
        except OSError: continue
        if not p.is_file(): continue
        if cwd_top and _ls_files(cwd, "--", w): continue
        if _in_bounds(p, home, cwd) and _produced(p, roots) and not box_denied(p) and box_ships_file(p, orig): continue
        if p not in seen and not ships_ref(p, orig, body, w, home, read_only, cwd): return True, False, _why("brief names a live file", body, w)
        seen.add(p)
    for w in _live_words(cwd, body, True):
        try: p = (pathlib.Path(cwd) / w).resolve()
        except OSError: continue
        if p.is_dir() and not _folder_boxable(cwd, w, p, roots, home):
            return True, False, _why("brief names a live file", body, w)
    for w, hits in _live_globs(cwd, body):
        rels = [os.path.relpath(h, cwd) for h in hits]
        if any(r.startswith("..") for r in rels): return True, False, _why("brief names a live file", body, w)
        tracked = (_ls_files(cwd, "-z", "--", *rels) or "").split("\0")
        held = {"/".join(t.split("/")[:n]) for t in tracked for n in range(1, t.count("/") + 2)}   # a tracked file and every folder above it
        if any(r not in held for r in rels): return True, False, _why("brief names a live file", body, w)
    allowed_named = allowed_text(pin_text(body))
    for orig, p, raw in named_mentions(allowed_named):
        if p in seen or _system_path(p, home): continue
        neg = mention_unread(allowed_named, raw)
        if p.exists():
            if neg: continue
            if p.is_file() and top and _run.git(top, "ls-files", "--error-unmatch", "--", str(p)):
                continue
            if p.is_file() and ships_ref(p, orig, body, raw, home, read_only, cwd):
                seen.add(p); continue
            if orig == p and root and p == root and root != home and mirror.manifest(_run.sandbox_ssh): same = True; continue
            if orig == p and p.is_relative_to(home) and mirror.holds(_run.sandbox_ssh, p, top, body, home): same = True; continue
            return True, False, _why("brief names host path", body, raw)
        if neg: continue
        if p.is_relative_to(home) and not write_ok(p, home, root, ro_write) and (not ro_write or brief_writes(allowed_named, raw, p) or brief_reads(allowed_named, raw, p) or _output_is(opts, p, cwd)):
            return True, False, _why("writes a host path", body, raw)
    op = opts.get("output")
    if op and output_outside(cwd, opts):
        raw = os.path.expanduser(str(op))
        try: p = pathlib.Path(raw).resolve()
        except OSError: p = None
        if p and (p.exists() or not write_ok(p, home, root, ro_write)):
            return True, False, _why("writes a host path", body, raw)
    return False, same, None
