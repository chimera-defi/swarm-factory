"""Is the output good enough: the ok gate, the check runner and the no-work decisions.

accept() asks here whether an ok job met its output/check contract, and the runner asks whether a finished job
really changed nothing; the runner reaches it through configure(). Landed and review checks come from core.reviews."""
from __future__ import annotations
import logging

import os, pathlib, re, shutil, subprocess, tempfile, time

from swarm.core import config as _config, history as _history, settings
from swarm.core import secrets as _secrets
from swarm.core.brief import without_retry_note
from swarm.core import reviews as _reviews
from swarm.core import telemetry_parse as _tp
from swarm.core.boxcmd import box_cmd
from swarm.core.landing import state as _landing_state
from swarm.core.paths import fit_id

_run = None   # the runner module, set by configure: this module may not import it
RULINGS = None   # routing.RULINGS, taken at configure: run.RULINGS reads and patches it

def _stamp_iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def configure(run_module=None):
    """Wire the runner module and its config; called once by the runner at import."""
    global _run, RULINGS
    if run_module is not None:
        _run = run_module
        RULINGS = run_module.routing.RULINGS


def report_only_diff(path, base, head="HEAD", tid=""):
    """True when base..head needs no review: the landing train's own report-only rule, so a branch it waits on gets one (a report the brief asks for is work to land)."""
    train = _run.merge_train
    brief = train._brief_text(_run.ROOT, train._base_tid(tid)) if tid else ""
    return train._report_only_branch(path, head, base, train.requested_files(brief), brief)


def reviewable_diff(path, base, head="HEAD", tid=""):
    """True when base..head changes anything beyond whitespace/blank-line-only content (renames, mode changes and empty-file create/delete included), or when a low-risk docs-only skip rejects it for tid."""
    if report_only_diff(path, base, head, tid): return False
    if tid and _reviews.docs_review_skip(str(path), base, head, tid): return False
    ns = _run.git(path, "diff", "-w", "--ignore-blank-lines", "--numstat", f"{base}..{head}") or ""
    for line in ns.splitlines():
        c = line.split("\t")
        if len(c) >= 2 and (c[0] == "-" or c[1] == "-" or c[0] not in ("0", "") or c[1] not in ("0", "")):
            return True
    return bool(_run.git(path, "diff", "-w", "--ignore-blank-lines", "--summary", f"{base}..{head}"))


def named_report_file(task):
    """A report/output file the brief's REPORT: line or output: option names, else None."""
    return _run.telemetry.report_name(task.get("brief", "") or "") or (task.get("opts") or {}).get("output") or None


WRITE_ASK = re.compile(r"(?:^|[.;:]\s+|\n)[-*\s]*(?:\d+[.)]\s*)?Write\s+(?:[^\n]{0,160}?\b(?:to|into|at)\s+)?[`'\"]?(/[^\s`'\"]+\.\w+)")

def named_output(task):
    """True when the brief demands a concrete output that exists: paths:/collect: headers, or a report:/output:/artifact: file written since the job started in the worktree/cwd/sandbox."""
    o = task.get("opts", {})
    if o.get("paths") or o.get("collect"): return True
    where = (task["tree"][1] if task.get("tree") else task.get("cwd", ""))
    if (out := o.get("output")):
        p = pathlib.Path(os.path.expanduser(out)); p = p if p.is_absolute() else pathlib.Path(where) / p
        try:
            if not p.exists(): return False
            start = task.get("t_start")
            return not start or p.stat().st_mtime > start
        except OSError:
            return False
    if not named_report_file(task):
        start = task.get("t_start")   # "Write /abs/file.md": a deliverable outside the worktree, written during the run
        for path in WRITE_ASK.findall(task.get("brief", "") or "") if start else ():
            try:
                if os.stat(path).st_mtime > start: return True
            except OSError: pass
        return False
    return _run.telemetry.report_present(_run.ROOT, task["id"], task.get("brief", ""), where or None)


UNREADABLE_REVIEW = re.compile(r"""(?is)review blocked:|could not (?:be )?read\s+(?:the\s+|its\s+|this\s+|any\s+)?diff\b|\bdiff\b\s+(?:\w+\s+)?(?:could not (?:be )?read|not readable)|\b(?:git\s+)?diff\b\s+(?:cannot run|could not run|could not be run|failed)|not in this worktree|no [`'"]?(?:main|master)[`'"]? ref|shallow (?:fetch|clone|checkout)|fatal: (?:bad revision|unknown revision|ambiguous argument|Needed a single revision|no merge base)""")


def review_unreadable(text, batched=False):
    """True when a review says it could not read its git diff; a verdict in its last message stands unless that message says so."""
    final = _run.land_ready.final_message(text)
    if _run.land_ready.review_outcome(final)[0]: return not batched and bool(UNREADABLE_REVIEW.search(final))
    return bool(UNREADABLE_REVIEW.search(text or ""))


BLOCKED_LINE = re.compile(r"[ \t]*(BLOCKED|NO HOST DATA)\b(?!\W*(?:none|nothing|0)\b)[*_]*[ \t]*(?::|[-–—](?=\s|$)|$)", re.I)
BLOCKED_VERDICT = re.compile(r"(?i)^[ \t]*blocked\s*:(?!\W*(?:none|nothing|0)\b)")
MISSING = re.compile(r"(?i)no such file|not found|absent|missing|does not exist|NO HOST DATA")


def _blocked_verdict_line(text):
    for line in (text or "").splitlines():
        if BLOCKED_VERDICT.match(line): return " ".join(line.split())
    return ""


def _report_blocked_verdict(tree, commits):
    for f in commits:
        if not f.endswith(".md"): continue
        try: line = _blocked_verdict_line((pathlib.Path(tree[1]) / f).read_text(errors="replace"))
        except OSError: continue
        if line: return line
    return ""


def blocked_report(text, tree, head, box=False):
    """Only a blocked verdict with report-only changes permits a reset; code changes are kept.
    A box run that says a host path is missing, without the BLOCKED word, never half-passes either."""
    final = (text or "").rsplit("\x1b[0m", 1)[-1].strip()
    lines = final.splitlines()
    opening = lines[0] if lines and BLOCKED_LINE.match(lines[0]) else ""
    # A rename into a report also deletes the source. A failed diff proves nothing.
    names = _run.git(tree[1], "diff", "--name-only", "--no-renames", head)
    commits = [f for f in (names or "").splitlines() if f]
    untracked = _run.git(tree[1], "ls-files", "--others", "--exclude-standard", "-z")
    commits.extend(f for f in (untracked or "").split("\0") if f)
    report_only = names is not None and untracked is not None and all(f.endswith(".md") for f in commits)
    verdict = _blocked_verdict_line(final) or _report_blocked_verdict(tree, commits)
    if opening or (verdict and report_only):
        return ("all" if report_only else "part"), _scrub_check(" ".join((opening or verdict).split()))
    for line in lines[1:]:
        if not (BLOCKED_LINE.match(line) and MISSING.search(line)): continue
        if re.search(r"(?<![\w.~/])/\w[\w./+-]+", line) or re.search(r"(?i)\bNO HOST DATA\b", line):
            return "part", _scrub_check(" ".join(line.split()))
    if box:
        why = _host_data_missing(lines, tree)
        if why: return "part", _scrub_check(why)[:200]
    return "", ""


_HOST_MISSING_WORD = re.compile(r"(?i)\b(?:no such file|not found|cannot find|could not find|couldn't find|unable to find|absent|missing|does not exist|no host data|could not (?:read|open|access)|cannot (?:read|open|access)|unreadable|not mounted)\b")
_HOST_PATH = re.compile(r"(?<![\w.~/])((?:~/|/)[^\s'\"`)\]|,;:]{1,160}[\w./+-])")
_SKIP_HOST_ROOTS = ("/tmp", "/dev", "/proc", "/sys", "/run", "/var/tmp")


_HOST_MISSING_PROX = 20


def _host_data_missing(lines, tree):
    """A box run that says host data is missing, without the BLOCKED word: the path it could not read exists on this host outside the job's worktree. The missing word must be close to the path, not elsewhere in report prose."""
    top = tree[1] if tree else None
    for line in lines:
        words = list(_HOST_MISSING_WORD.finditer(line))
        if not words: continue
        for pm in _HOST_PATH.finditer(line):
            if not any((m.start() - pm.end() if m.start() >= pm.end() else pm.start() - m.end()) <= _HOST_MISSING_PROX for m in words): continue
            try: p = pathlib.Path(os.path.expanduser(pm.group(1))).resolve()
            except OSError: continue
            if not p.exists() or any(p.is_relative_to(pathlib.Path(r)) for r in _SKIP_HOST_ROOTS): continue
            if top and p.is_relative_to(pathlib.Path(top)): continue
            return " ".join(line.split())
    return ""


READ_ONLY_REVIEW = re.compile(r"""(?is)\b(?:nothing was executed|commands? run:\s*none\b|no checkout\b|\b(?:has|have|with)\s+no (?:git|python3?|checkout)\b|\b(?:ran|run|runs) no tests?\b|\bno tests? (?:were |was )?(?:run|executed)\b|\bnothing (?:was )?(?:run|executed)\b)""")


def _note_only(task, log, section=None):
    """A land on code from a lane with no checkout is kept as a note: mark its log so landing skips it, and ask once for a lane that can run the tests."""
    tid, _, lane = log.removesuffix(".log").partition(".")
    if _run.land_ready.config.has_checkout(_run.pools.R["lanes"].get(lane, {})) or _reviews.lands_only_prose(task["cwd"], tid, section if section is not None else task.get("brief", "")): return False
    (_run.OUT / (log.removesuffix(".log") + _run.land_ready.NOTE_ONLY)).write_text("")
    if not task["id"].endswith("-retry"):
        requeue_once(task, f"The land from {lane} is a note only: it has no checkout and this diff changes code. It needs a lane with a checkout that runs the tests.")
    return True


BATCH_VERDICT = re.compile(r"(?im)^[ \t>*_`#-]*VERDICT[ \t]+[*_`]*(rv-[A-Za-z0-9_.-]+?)[*_\x60 \t]*:[*_\x60 \t]*(.+?)$")


def _batch_verdicts(task, log, text):
    """Only publish decisions for the reviews actually assigned to this batch."""
    parts = re.split(r"(?m)^## \d+\. (rv-\S+) \(", task.get("brief", ""))
    sections = dict(zip(parts[1::2], parts[2::2]))
    found = {}
    for m in BATCH_VERDICT.finditer(_tp.ANSI_RE.sub("", text or "")):
        value = m[2].strip().rstrip("*_`~").strip()
        if m[1] in sections and not re.match(r"(?i)land\s*\|\s*fix\s*\|\s*drop", value) and _run.land_ready.review_outcome(f"VERDICT: {value}")[0]:
            found[m[1]] = value
    if not found:
        return None
    lane = log.removeprefix(task["id"] + ".").removesuffix(".log") or "any"
    try:
        _run.OUT.mkdir(exist_ok=True)
        for member, value in found.items():
            name = f"{member}.{lane}.log"
            land = _run.land_ready.review_outcome(f"VERDICT: {value}")[0] == "land"
            note = land and _note_only(task, name, sections[member])
            (_run.OUT / name).write_text(f"VERDICT: {value}\n")
            if not note:
                (_run.OUT / (name[:-4] + _run.land_ready.NOTE_ONLY)).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        (_run.ROOT / "reports").mkdir(exist_ok=True)
        lines = [f"VERDICT {m}: {v}" for m, v in found.items()]
        (_run.ROOT / "reports" / f"{task['id']}.md").write_text("\n".join(lines) + "\n\n" + "\n".join(text.splitlines()[-20:]) + "\n")
    except OSError:
        pass
    return "; ".join(f"{m} {v}" for m, v in found.items())[:200]


def report_review(task, log):
    """Write reports/<id>.md (last VERDICT: line + log tail) for a finished rv job and return the verdict, else None.
    A review that could not read its diff has no verdict, never a 'fix first' against the branch; one that ran nothing is marked read only.
    A batched rvb review also writes one log per member verdict so ready.verdict sticks per member."""
    try: text = _tp.worker_text((_run.OUT / log).read_text(errors="replace"))
    except OSError: return None
    if task["id"].startswith("rvb-") and not task["id"].startswith("rvb-land-"):
        if review_unreadable(text, True): return None
        return _batch_verdicts(task, log, text)
    line = _run.land_ready.review_outcome(text)[1]   # the parser the train uses: a bare "fix first" counts, code output does not
    vs = [line] if line else []
    if vs and review_unreadable(text, task["id"].startswith(("rvb-", "rbb-"))): return None
    if vs and READ_ONLY_REVIEW.search(text):   # only a plain land is marked, and only while it still reads as land
        marked = re.sub(r"(?i)(\bland\b)", r"\1 (read only)", vs[0], count=1)
        if [_run.land_ready.review_outcome(x)[0] for x in (vs[0], marked)] == ["land", "land"]: vs[0] = marked
    if vs and _run.land_ready.review_outcome(vs[0])[0] == "land" and _note_only(task, log): vs[0] = re.sub(r"(?i)(\bland\b)", r"\1 (note only, no checkout)", vs[0], count=1)
    if vs: (_run.ROOT / "reports").mkdir(exist_ok=True); (_run.ROOT / "reports" / f"{task['id']}.md").write_text(vs[0] + "\n\n" + "\n".join(text.splitlines()[-20:]) + "\n")
    return _short_verdict(re.sub(r"(?i)^.*?\bVERDICT:\s*", "", vs[0])) if vs else None


def _short_verdict(text, limit=200):
    """A verdict reason fit for a STATUS row: cut at a sentence end when one falls inside the limit, else at a word boundary; ellipsis marks a cut."""
    text = (text or "").strip()
    if len(text) <= limit: return text
    head = text[:limit]
    ends = [head.rfind(p) for p in (". ", "; ", "? ", "! ", "\n")]
    cut = max(ends)
    if cut > 0: return head[:cut + 1]
    sp = head.rfind(" ")
    return (head[:sp].rstrip() + " …") if sp > 0 else head + "…"


def frame_context(cwd, tree):
    """The brief line that tells the job where it writes: its own branch/worktree, or the live directory (item 6: live vs branch)."""
    if not tree: return f"\nYou are editing the live directory {cwd} in place: no git branch, changes apply to the live files."
    line = f"\nYou are in a fresh git worktree of {tree[0]} on branch {tree[2]}; work and commit here. Do not merge or push unless the brief says so. Your worktree is {tree[1]}; edit and commit files only there, never in the shared checkout {tree[0]}. Each PASS claim in your report names the test that showed it and what that test does NOT cover."
    tid = tree[2].removeprefix("lane/").removesuffix("-swarm")
    if not tid.startswith(("rv", "rb-", "rbb-", "res-", "resb-")) and tid == _run.base(tid):   # reviews, resolvers and follow-ups start from existing work
        line += " Check git log and lane/* for an existing fix first and report its sha instead of redoing it; if a problem does not reproduce, say so and change nothing."
    return line


def output_line(tree, output):
    """The brief line naming the exact output: path. The header itself never reaches the model, so without this line it guesses a file name."""
    p = os.path.expanduser(output)
    if tree and os.path.isabs(p):
        rel = next((os.path.relpath(p, top) for top in (tree[1], tree[0]) if pathlib.Path(p).is_relative_to(top)), None)
        if rel is None and _run.routing.privacy_scan(p):
            return f"\nThe output path of this job is {p}. It is private: write the file only there, with no copy and no commit in this worktree."
        if rel is None:
            return f"\nThe output path of this job is {p}: write the file only there, outside this repo's tree, with no copy and no commit in this worktree."
        p = rel
    if tree: return f"\nThe output path of this job is {tree[1]}/{p}: write the file there under exactly that name and commit it with `git add -f`. Never commit in the brief's cwd or any other checkout."
    return f"\nThe output path of this job is {p}: write the file there under exactly that name."


LEAVE_BEHIND = "Leave behind something usable: a commit on your branch or the named report file; a run that leaves neither is nothing usable."
def report_commit_line(tree, brief="", output=""):
    """The brief line that pins a read-only audit/report brief's commit to the job's own worktree, never the brief's cwd or another checkout; a private report is not committed at all."""
    lead = "\n" + LEAVE_BEHIND
    private = _config.site_path("priv_reports").name
    if private in f"{brief}\n{output or ''}":
        return lead + (f"\nThe output path of this job is {output}." if output else "") + f"\nA report under {private} is private: write it only to that full path, with no copy and no commit in this worktree. Commit any other report with `git add -f`."
    if output: return lead + output_line(tree, output)
    if tree:   # a box sends back only commits and named files; landing keeps a REPORT* name off main
        name = f"REPORT-{tree[2].removeprefix('lane/').removesuffix('-swarm')}.md"
        return lead + f"\nA read-only audit/report brief must commit its report, as {name} unless the brief names a file, with `git add -f` inside this worktree only: {tree[1]}; never commit in the brief's cwd or any other checkout."
    return lead + "\nA read-only audit/report brief must commit its report with `git add -f` so tidy can remove the worktree."


def search_hygiene():
    """The brief line against filesystem-wide searches, naming site.usual_places when set."""
    places = ", ".join(_run.routing.site("usual_places"))
    return ("\nNever search the whole filesystem or all of the home directory: search the checkout, use `command -v NAME` for tools"
            + (f", and look in the usual places for what jobs hunt: {places}" if places else "") + ".")

CHECK_ENV_PREFIXES = ("SWARM_", "CRSS_", "AGENT37_", "OPENCODE_")
CHECK_ENV_EXACT = {"AGENT", "DEVIN_DELEGATE_TIMEOUT", "NOTIFY_SOCKET"}
CHECK_ANSI = re.compile(r"\x1b\[[0-9;]*m")   # also read by run.stray_marker through the flat forward
CHECK_FAILURE = re.compile(r"(?i)\b(?:fail(?:ed|ing|ure|ures)?|errors?|exceptions?|traceback|panic|fatal|assertionerror|segmentation fault|core dumped|killed|terminated|aborted|not ok|not found|\w*error|\w*exception)\b|✕|✗")
CHECK_DURATION = re.compile(r"\b\d+(?:\.\d+)?\s*(?:seconds?|secs?|minutes?|mins?|ms|us|µs|ns|s)\b")
CHECK_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
CHECK_ADDR = re.compile(r"0x[0-9a-fA-F]+")


def check_env():
    """Environment for a brief's check: host variables without the swarm-only ones, and without one whose value is a loaded secret."""
    known = {str(v) for v in _secrets.known_values()}
    return {k: v for k, v in os.environ.items()
            if not k.startswith(CHECK_ENV_PREFIXES) and k not in CHECK_ENV_EXACT and str(v) not in known}


def _scrub_check(text):
    """A check's or report line's output may echo a host variable: scrub every secret value out before it reaches a row.
    Path-like variables (PATH, PWD, HOME) are left alone so tails keep naming real paths."""
    values = [v for v in _secrets.env_secret_values(os.environ) if v and len(str(v)) > 11 and not str(v).startswith(("/", "~"))]
    return _secrets.scrub(text or "", values=values)


def run_check(cmd, where, env):
    """(exit code, output) for one `check:` command run in `where` with `env`; the code is None when it could not run."""
    with tempfile.TemporaryDirectory(prefix="swarm-check-") as td:
        e = {**(env or {}), "TMPDIR": td, "TEMP": td, "TMP": td}
        try:
            r = subprocess.run(cmd, shell=True, cwd=where, capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL, env=e)
        except (OSError, subprocess.TimeoutExpired) as e2:
            return None, str(e2)[:160]
        return r.returncode, _scrub_check(r.stdout + r.stderr)


def check_failures(text, where):
    """Normalized failure lines in a check's output: a job is excused only when the base shows every one of them."""
    out = set()
    for line in (text or "").splitlines():
        s = CHECK_ANSI.sub("", line).strip()
        if not s or not CHECK_FAILURE.search(s): continue
        s = CHECK_ADDR.sub("<addr>", CHECK_DURATION.sub("<t>", CHECK_UUID.sub("<uuid>", s.replace(str(where), "<wt>"))))
        out.add(" ".join(re.sub(r"\d+", "#", s).split()))
    return out


def link_check_deps(src, dst):
    """Link the job worktree's ignored and untracked dependency directories into the base worktree for its check; how many links were made."""
    src, dst = pathlib.Path(src), pathlib.Path(dst)
    names = {l.rstrip("/").split("/", 1)[0] for extra in (("--ignored",), ())
             for l in (_run.git(src, "ls-files", "--others", *extra, "--exclude-standard", "--directory") or "").splitlines()}
    made = 0
    for name in sorted(names):
        s, d = src / name, dst / name
        if name and s.is_dir() and not d.exists():
            try: d.symlink_to(s, target_is_directory=True); made += 1
            except OSError: pass
    return made


BOX_GAP = re.compile(r"No module named|No such file or directory|command not found|git <command>|unknown revision|bad revision|Unable to find lockfile")

def check_on_box(cmd, wt, env):
    """The check on a box through boxrun when it is installed; (None, None) when the box cannot run it, so the host runs it."""
    if not shutil.which("boxrun"): return None, None
    try: r = subprocess.run(["boxrun", str(wt), box_cmd(cmd, wt)], capture_output=True, text=True, timeout=900, env=env)
    except (OSError, subprocess.TimeoutExpired): return None, None
    if r.returncode in (2, 3, 75, 124, 126, 127) or r.returncode >= 128: return None, None   # no box slot, transport or box timeout: the host re-runs it, never a block
    out = r.stdout + r.stderr
    if r.returncode and BOX_GAP.search(out): return None, None   # box lacks a module, tool or lockfile the host has: the host re-runs it, never a false check_failed
    return r.returncode, _scrub_check(out)

def run_check_box(cmd, where, env):
    """(exit code, output) for one check: on a box when boxrun can run it, else on the host."""
    rc, text = check_on_box(cmd, where, env)
    return (rc, text) if rc is not None else run_check(cmd, where, env)

def check_fails_on_base(tree, cmd, env, rc, text):
    """True when the base commit fails the check the same way, run in a throwaway worktree: the base must not excuse a job that broke more."""
    top, base = tree[0], tree[3]
    if not base: return False
    tmp = tempfile.mkdtemp(prefix="sw-check-base-"); wt = pathlib.Path(tmp) / "tree"
    try:
        if _run.git(top, "worktree", "add", "--detach", str(wt), base) is None: return False
        deps = link_check_deps(tree[1], wt)
        brc, btext = run_check_box(cmd, str(wt), env) if not deps else run_check(cmd, str(wt), env)   # linked host deps do not reach a box: the host re-runs it
        return brc is not None and brc == rc and check_failures(text, tree[1]) <= check_failures(btext, str(wt))
    finally:
        _run.git(top, "worktree", "remove", "--force", str(wt)); shutil.rmtree(tmp, ignore_errors=True); _run.git(top, "worktree", "prune")


def committed_report(task, path):
    """The one report file of the same type this job's own commits added, standing in for a missing output: file; copied to `path` when it is not there already. None when there is no such file, or more than one.
    The copy the prompt asks for (reports/<name>) wins; a report committed under this job's work/<id>/ folder counts as that same path; a private report never counts."""
    tree = task.get("tree"); start = task.get("start") or (tree and tree[3])
    if not start: return None
    added = [f for f in (_run.git(tree[1], "diff", "--no-renames", "--diff-filter=A", "--name-only", f"{start}..HEAD") or "").splitlines() if f.endswith(path.suffix) and _config.site_path("priv_reports").name + "/" not in f]
    want = f"reports/{path.name}"; pre = f"work/{task.get('id')}/"
    norm = lambda f: f[len(pre):] if f.startswith(pre) else f
    added = ([f for f in added if norm(f) == want] or [f for f in added if norm(f).lower() == want.lower()]
             or [f for f in added if f.startswith(pre) and norm(f) == path.name]
             or [f for f in added if f.startswith(pre) and norm(f).lower() == path.name.lower()]
             or [f for f in added if _run.merge_train.REPORT_FILE.search(norm(f))])
    if added:
        pick = min(added, key=lambda f: (f != want, f != want.lower(), f.startswith(pre)))
        added = [f for f in added if norm(f) != norm(pick) or f == pick]
    if len(added) != 1: return None
    found = pathlib.Path(tree[1]) / added[0]
    if not found.is_file() or found.is_symlink(): return None
    _run.note("-", task["id"], "output taken from", added[0])
    if found.resolve() == path.resolve(): return found
    try: path.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(found, path)
    except OSError: return None
    return path


def output_path(task, where):
    """The brief's output: path; one inside the repo's own checkout is read in the job's worktree, where the job was told to write it."""
    p = pathlib.Path(where) / os.path.expanduser(task["opts"]["output"]); tree = task.get("tree")
    if tree and not p.is_relative_to(tree[1]):
        for top in (tree[0], task.get("shared")):
            if top and p.is_relative_to(top): return pathlib.Path(tree[1]) / p.relative_to(top)
    return p


def missing_output_detail(task):
    """The missing named output file reason for a task, else ""."""
    o, tree = task.get("opts") or {}, task.get("tree")
    where = tree[1] if tree else task.get("cwd", "")
    try:
        if o.get("output"):
            p, asked, start = output_path(task, where), pathlib.Path(where) / os.path.expanduser(o["output"]), task.get("t_start")
            if p.exists() or (start and asked.is_file() and asked.stat().st_mtime > start): return ""
            return f"output file {o['output']} is missing"
        name = named_report_file(task)
        if name and not _run.telemetry.report_present(_run.ROOT, task["id"], task.get("brief", ""), where): return f"output file {name} is missing"
    except (OSError, KeyError, TypeError): pass
    return ""


def output_gate(task, state):
    """Why an ok job's contract is unmet (missing `output:` file, failing `check:` command or a blocked report), else None. The check runs in the worktree."""
    if state != "ok": return None
    if task.get("blocked_report"): return "fail blocked"
    o, tree = task.get("opts", {}), task.get("tree")
    where = tree[1] if tree else task["cwd"]
    if o.get("output"):
        p, asked, start = output_path(task, where), pathlib.Path(where) / os.path.expanduser(o["output"]), task.get("t_start")
        if not p.exists() and start and asked.is_file() and asked.stat().st_mtime > start: p = asked   # written this run at the exact live path the brief names
        if not p.exists() and (p := committed_report(task, p)) is None:
            task["check_tail"] = f"output file {o['output']} is missing"
            return "fail missing_output"
        if start and p.stat().st_mtime <= start:
            task["check_tail"] = f"output file {o['output']} is older than the job start"
            return "fail stale_output"
    elif named_report_file(task):
        if not _run.telemetry.report_present(_run.ROOT, task["id"], task.get("brief", ""), where):
            task["check_tail"] = f"output file {named_report_file(task)} is missing"
            return "fail missing_output"
    if (cmd := o.get("check")):
        env = check_env(); t0 = time.time(); rc, text = run_check_box(cmd, where, env)
        task["tests_started"] = _stamp_iso(t0); task["tests_ended"] = _stamp_iso(time.time())
        if rc != 0:
            task["check_tail"] = text.strip()[-160:]
            if rc is not None and tree and check_fails_on_base(tree, cmd, env, rc, text):
                task["check_base_failed"] = (text or "").strip()[-160:]
                return None
            return "fail check_failed"
    return None


def accept(lane, task, state):
    """Gate an ok job; only a job that passes moves the host lane/* branches its box parked. Returns the gate's failure or None."""
    why = output_gate(task, state)
    if state == "ok" and not why and task.get("box_moves"):
        try: moved, left = _run.sandbox.promote_refs(task["tree"][0], task["id"], task["box_moves"], task["tree"][2], lambda b: _run.rebase.running(_run.ROOT, b, own=task["id"]))
        except Exception as e: moved, left = [], [f"{n} ({type(e).__name__})" for n in task["box_moves"]]   # a raise here would kill the lane thread
        if moved: _run.note(lane, task["id"], "box branches brought back", ", ".join(moved))
        if left: _run.note(lane, task["id"], "box branches left parked", ", ".join(left))
    return why


REQUEUE_TARGET_PREFIX = re.compile(r"^(?:rv\d*|resb?|rbb?|req)-")
REQUEUE_ROUNDS = re.compile(r"(?:-again\d*|-cont|-retry|-rq)+$")


def requeue_target(tid):
    """The build id whose branch a retry/continuation of tid carries: the reviewed/resolved target of an rv-/rb-/res- job,
    else tid itself with its -cont/-again/-retry/-rq rounds stripped."""
    return REQUEUE_ROUNDS.sub("", _landing_state.resolver_tid(tid or "").removesuffix("-nodiff"))


REDO_MARK = re.compile(r"(?m)^Redo after drop \(LOST\):")   # dropped.build_redo writes it into the -again brief


def dropped_target(tid, target, body="", root=None):
    """True when the build this job carries on was dropped. A redo queued after a drop, and its review or retry, stands on its own: only a drop of the redo itself counts."""
    root, strip = pathlib.Path(root or _run.ROOT), REQUEUE_ROUNDS
    own = re.sub(r"(?:-cont|-retry|-rq)+$", "", _landing_state.resolver_tid(tid or "").removesuffix("-nodiff"))
    if m := re.search(re.escape(target) + r"-again\d*$", own): own = m[0]   # rb-<repo>-X-again
    if REDO_MARK.search(body or "") or REDO_MARK.search(_run.land_ready.landing_state.brief_text(root, own)):
        if not re.search(r"-again\d*$", own): return False
        target, strip = own, re.compile(r"(?:-cont|-retry|-rq)+$")
    if {target, f"lane/{target}-swarm"} & _run.land_ready.dropped_branches(root): return True
    return any(c.status == "dropped" and c.job_id and not REQUEUE_TARGET_PREFIX.match(c.job_id) and _landing_state.norm_tid(strip.sub("", c.job_id.removesuffix("-nodiff"))) == _landing_state.norm_tid(target)
               for c in _history.rows(_history.status_file(root)))


def target_landed_or_dropped(task, root=None):
    """Why requeuing this task would redo finished work, else "": its target branch already landed or was dropped."""
    tid, root, cwd = task.get("id") or "", pathlib.Path(root or _run.ROOT), task.get("cwd") or ""
    repo = _reviews.repo_root(cwd) if cwd else ""
    tgt = _reviews.resolver_target(tid, repo, task.get("brief")) if tid.startswith(("res-", "resb-", "rb-", "rbb-")) else requeue_target(tid)
    if not tgt: return ""
    try:
        if repo and os.path.isdir(repo) and (_reviews.branch_landed(tgt, repo) or _run.lp.landed_proof(repo, f"lane/{tgt}-swarm", _run.rebase.default_branch(repo), status_file=_history.status_file(root))[0]):
            return f"target {tgt} already landed"
    except Exception as exc: logging.getLogger(__name__).debug("landed proof check failed: %s", type(exc).__name__)
    return f"target {tgt} already dropped" if dropped_target(task.get("id") or "", tgt, task.get("brief"), root) else ""


def requeue_once(task, why, lane_hint="any", root=None, on_stuck=None):
    """Write one <round>-retry.md with `why`; at 3+ fail/noop/stopped rows park it with stuck(). A landed/dropped target is skipped, returning True.
    A job whose own report already gave the drop verdict is closed as swarm drop does instead of retried."""
    root = pathlib.Path(root or _run.ROOT); b = _run.round_of(task["id"])
    try: text = task["file"].read_text()
    except (OSError, KeyError): text = ""
    try:
        lg = task.get("log") or next(iter(sorted((_run.OUT).glob(f"{task['id']}.*.log"), key=lambda p: p.stat().st_mtime, reverse=True)), None)
    except OSError:
        lg = task.get("log")
    if lg and _run.report_drop_verdict(task, pathlib.Path(lg).name) and _run.close_drop_report_job(task, lane_hint or "any", pathlib.Path(lg).name):
        _run.note("-", task["id"], "requeue skipped", "report drop verdict closed the job"); return True
    if (done := target_landed_or_dropped(task, root)):
        _run.note("-", task["id"], "requeue skipped", done); return True
    idle = "made no changes"
    twice_idle = idle in why and idle in text   # second no-change ending: park it, never a third try (12-22)
    if twice_idle or sum(_run.round_of(c.job_id) == b and (c.status == "fail" or c.status.startswith("fail ") or c.status in ("noop", "no_work", "stopped", "timeout")) for c in _history.rows(_history.status_file(root))) >= 3:
        if not (root / "STUCK.md").exists() or f"`{task['id']}`" not in (root / "STUCK.md").read_text():
            (on_stuck or (lambda t, l, w: _run.stuck(t, l, w, t.get("log") or "-")))(task, lane_hint, why)
        return False
    if not (text.startswith("cwd:") and re.search(r"(?m)^lane:", text)):
        o = task.get("opts") or {}
        text = f"cwd: {task.get('cwd', '')}\nlane: any\n" + (f"review: {o['review']}\n" if o.get("review") else "") + f"{task.get('brief', '')}"
    text = _run.sr.with_by(_run.brief_reason.repair_cwd(text, b), f"run:{_run.spawn_owner(task)}")
    _run.queue_brief(root / "queue" / f"{fit_id('', b, '-retry')}.md", re.sub(r"(?m)^lane: .*$", f"lane: {lane_hint}", text, count=1).rstrip("\n") + f"\n{why}\n")
    return True


def revise_failed(task, lane, state, detail=""):
    """Revise a failed brief in place before its retry: keep its text, replace any older failure note with the latest error."""
    try: f = task["file"]; text = f.read_text()
    except (OSError, KeyError, AttributeError): return False
    text = without_retry_note(text)
    clean = _run.routing.redact(_run.pools.scrub(_tp.oc2_plain(detail or "")), _run.pools.R)
    err = "" if _run.routing.privacy_scan(clean, _run.pools.R) else " ".join(clean.split())[-300:]
    note = f"Previous attempt on {lane} failed ({state})" + (f": {err}" if err else "") + ". Try a different approach and fix this before ending."
    f.write_text(text + ("" if text.endswith("\n") else "\n") + note + "\n")
    return True


def gate_requeue(task, why):
    """One retry with the same brief; a missing output or failing check costs one requeue, not a lane loop."""
    try: text = task["file"].read_text()
    except (OSError, KeyError): text = task.get("brief", "")
    if "Previous attempt ended ok but" in text: return False   # already retried once: the STATUS "requeued" rows are not counted by the attempt cap
    return requeue_once(task, f"Previous attempt ended ok but {why.removeprefix('fail ')}; satisfy it before ok.")


NO_CHANGE = (r"nothing (?:was |has been )?changed|no changes?(?: (?:were |was )?(?:made|needed))?|made no changes|"
             r"nothing (?:to|needed to) change|nothing need(?:s|ed) changing|(?:branch|work) (?:is )?obsolete|(?:does not|doesn't|did not|didn't) reproduce|(?:main|master) already (?:has|contains|carries)|"
             r"already (?:integrated|merged|carry|carri\w*)|nothing (?:was |has been |has |had been |had )?landed|"
             r"(?:no|zero) (?:branches? )?(?:was |were )?landed|landed(?:\s*[:=]\s*|\s+)(?:none|nothing|0)\b|"
             r"left wait(?:s|ing)")
NOT_FOUND = r"could\s*not find|couldn't find|cannot find|can't find|unable to find"
NOOP_REPORT = re.compile(rf"(?i)\b({NO_CHANGE}|{NOT_FOUND})\b")


def report_noop(log_name, pat=NOOP_REPORT):
    """True when the job's REPORT (or last few output lines) says nothing changed / could not find."""
    try: text = _tp.oc2_plain((_run.OUT / log_name).read_text(errors="replace"))
    except OSError: return False
    lines = [l for l in text[-6000:].splitlines() if l.strip() and not l.startswith("box-")]   # not the box's own closing speed and token lines
    report = [l for l in lines if re.search(r"(?i)\breport\s*:", l)]
    probe = _config.NEGATED_ALREADY_DONE_TEXT.sub("", "\n".join(report if report else lines[-10:]))   # "not already merged" is not an already-done answer
    return bool(re.search(pat, probe))


def empty_ok(tid):
    """True for the sweeps and resolvers whose brief says "none: stop and report none": a no-diff ending is their answer, not a stall."""
    return _run.base_all(tid).startswith(("hunt-", "sec-", "res-", "resb-", *settings.get("site.noop_ok_prefixes")))


def ask_report_written(task):
    """True when a queued `swarm ask` job wrote its report (committed or in its own cwd): a read-only answer, not a lane no-op."""
    tree = task.get("tree")
    changed = (_run.git(tree[1], "diff", "--name-only", f"{task.get('start') or tree[3]}..HEAD") or "").splitlines() if tree else []
    where = tree[1] if tree else task.get("cwd") or ""
    return _config.ask_report_written(task.get("id", ""), where, task.get("t_start"), changed)


def noop_task(task):
    """A brief that asked for edits, files or a report and left nothing (not a review, resolved conflict, satisfied output or read-only sweep)."""
    if task["id"].startswith(("rv", "split-")) or _run.noop_expected(_run.base(task["id"])) or empty_ok(task["id"]) or named_output(task): return False
    if ask_report_written(task): return False   # an ask job's report is its answer, never a lane no-op
    if _run.routing.report_only(_run.base_all(task["id"]), task.get("brief", "")): return False   # report-only/read-only brief: no-change is its answer
    if _run.NOCHANGE_OK.search(task.get("brief", "")): return False
    if named_report_file(task): return True   # named report file absent: a silent ok no-change, even on a scan/plan brief
    return _run.telemetry.brief_type(task["id"], task["brief"]) == "build"


def rulings_done(task, log_name):
    """True when a residue-*/rnl-* brief returned a ruling for every branch it names (the rule lives in routing.rulings_done)."""
    try: log_text = _tp.oc2_plain((_run.OUT / log_name).read_text(errors="replace"))
    except OSError: log_text = ""
    return _run.routing.rulings_done(_run.base_all(task["id"]), task.get("brief", ""), log_text, getattr(_run, "RULINGS", None) or RULINGS)


CODE_FILE = re.compile(r"(?i)(?<![\w./-])[\w./-]+\.(?:py|[cm]?js|jsx|tsx?|go|rs|rb|java|c|h|cc|cpp|cs|php|sh|sql|json|ya?ml|toml|html?|s?css|vue|svelte|swift|kt|lua|tf|proto)\b")
REPORT_DOC_ASK = re.compile(r"(?i)\b(?:write|create|produce|generate|draft|save|publish|summari[sz]e|document|update|edit|change)\b[^\n]{0,60}\b(?:reports?|docs?|documentation|readme|markdown|notes?)\b|\b(?:reports?|docs?|documentation)(?:[- ]only\b|\s*:)|\w\.md\b")


def committed_only_md(task):
    """True when the job's commits since its start touch only markdown files."""
    tree = task.get("tree"); path, start = (tree[1], task.get("start") or tree[3]) if tree else (task.get("cwd"), task.get("start"))
    names = (_run.git(path, "diff", "--name-only", f"{start}..HEAD") or "").splitlines() if path and start else []
    return bool(names) and all(n.lower().endswith((".md", ".markdown")) for n in names)


CHECK_NOT_RUN = re.compile(r"(?i)could not (?:run|be run)|cannot run|unable to run|check (?:did not|could not|was not) run")


def ask_answered(task, log_text):
    """True when a queued `swarm ask` job answered in text: its final message is there and does not say the check could not run."""
    if not task["id"].startswith("ask-"): return False
    answer = _run.land_ready.final_message(log_text or "")
    return bool(answer) and not CHECK_NOT_RUN.search(answer)


def build_noop(task, got, log):
    """True when a build job really changed nothing: a committed result is work, unless a brief that names code files got only markdown."""
    if task.get("reported_nochange") or task.get("box_refs") or not noop_task(task) or rulings_done(task, log): return False   # an accepted no-change report or a full set of rulings is the answer; moved branches are work
    try: log_text = _tp.oc2_plain((_run.OUT / log).read_text(errors="replace"))
    except (OSError, TypeError): log_text = ""
    if ask_answered(task, log_text): return False   # an ask job's text answer is its answer, not a lane no-op
    if _run.routing.no_change_answer(log_text, _run.base_all(task["id"]), task.get("brief", "")): return False   # work already present (main/existing PR/worktree) is the answer, not a lane no-op
    if _run.routing.verdict_answer(task.get("brief", ""), log_text) and not named_report_file(task): return False   # the verdict a receipt audit asked for
    if _run.routing.output_answer(task.get("brief", ""), log_text): return False   # the bounded report/output/verdict answer the brief asked for
    if _run.routing.allow_nochange_answered(task.get("brief", ""), log_text): return False   # the brief allows no change and the job reports it: the report is the answer
    if re.search(r"\bcommits=[1-9]\d*", got or ""):
        brief = f"{task.get('brief') or ''}\n{(task.get('opts') or {}).get('paths') or ''}"
        return bool(CODE_FILE.search(brief)) and not REPORT_DOC_ASK.search(brief) and not _config.REPORT_OUTPUT_ASK.search(brief) and not named_report_file(task) and committed_only_md(task)
    return (got or "").startswith(("no-change", "commits=0")) or report_noop(log)


def no_work_brief(task, got):
    """True when the job finished with commits=0 on a code brief: not a doc pass, not a read-only audit/report brief."""
    if not (got or "").startswith(("no-change", "commits=0")): return False
    if task["id"].startswith(("doc", "docs")): return False
    if named_output(task) or empty_ok(task["id"]): return False
    return True
