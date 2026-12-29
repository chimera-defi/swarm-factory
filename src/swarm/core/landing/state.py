"""Landing state: one git/state access layer, the undo blocklist, branch family names and non-destructive archival."""

import functools
import fcntl
import json
import os
import pathlib
import re
import subprocess
import threading
from swarm.core import brief as _brief
from swarm.core.config import git_process

__all__ = [
    "archive_branch",
    "branch_family",
    "git_output",
    "git_text",
    "is_blocked_undo",
    "json_read",
    "json_write",
    "load_undo_blocklist",
    "job_report_files",
    "report_only_branch",
    "REPORT_DIFF",
    "report_only_or_empty",
    "requested_files",
    "run_git",
    "sibling_branches",
    "try_lock",
]

OPERATIONAL = re.compile(r"(rv\d?|rvb|res|resb|rb|rbb|req|land|prep-land|train)-")   # jobs that review, rebase or land another job's work

REPORT_PATTERN = r"(^|/)(RV\d?[-_][^/]*|REVIEW(?:[-_][^/]*)?|(?:LAND[-_])?REPORT[^/]*|AUDIT-[^/]*|[^/]*AUDIT(?:[_-]\d[\d_-]*)?)\.md$|(^|/)review\.notes(\.md)?$|^reports/[^/]*\.md$|(^|/)docs/audit/FINDINGS[^/]*\.md$|(^|/)[^/]*audit[^/]*/.*\.(?:png|jpe?g|webp|gif|bmp|avif)$|^out/(log|[^/]*report[^/]*|rv\d?[-_][^/]*\.log|review[^/]*\.log)$|(^|/)priv_reports/"
REPORT_FILE = re.compile(REPORT_PATTERN, re.I)   # a report unless the build changed the file
REPORT_DIFF = re.compile(r"^(?:reports|out)/|^[^/]+\.(?:md|tsv|png|jpe?g|webp|gif|bmp|avif)$", re.I)   # where a report-only brief leaves its report; docs/ holds real pages
_REPORT_NOTE = re.compile(REPORT_PATTERN, re.I)  # canonical notes classifier

# A job's own report at the repo root or in a dated folder: NAME_MMDD.md, REPORT.md, name-MMDD/ screenshots.
# Narrower than REPORT_PATTERN on purpose: an ordinary docs/audit/ change is not a job report.
JOB_REPORT_PATTERN = r"^(?:REPORT\.md|[^/]+_\d{4}\.md|[^/]+-\d{4}/.*\.(?:png|jpe?g|webp|gif|bmp|avif))$"
JOB_REPORT = re.compile(JOB_REPORT_PATTERN, re.I)


def try_lock(path, wait=False):
    """The open lock file when no other process holds it (closing it lets go), else None; wait blocks until it is free."""
    f = open(path, "a+")
    try: fcntl.flock(f, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close(); return None
    return f


def _changed_files(repo, branch, main):
    """Paths in the three-dot diff, or None when git cannot answer."""
    rc, out = git_output(repo, "diff", "--no-renames", "--name-only", f"{main}...{branch}")
    return None if rc else [f for f in out.splitlines() if f]


def _rel(path):
    path = str(path)
    return path[2:] if path.startswith("./") else path


def requested_files(text, include_paths=True):
    """Files a brief explicitly asks to write or name as output/report: paths:/output:/report: headers or write-intent lines."""
    files = set()
    keys = "paths|" if include_paths else ""
    for m in re.finditer(rf"(?im)^(?:{keys}output|outputs|artifact|report):[ \t]*(.*)$", text or ""):
        files.update(_rel(x) for x in re.split(r"[,\s]+", m.group(1).strip().strip("`'\"")) if x)
    files.update(_rel(x) for x in _brief.body_write_files(text or ""))
    return files


def _rel_in(cwd, top, tok):
    """(repo-relative path, checkout path) of a file token inside the repo, else ()."""
    p = pathlib.Path(os.path.expanduser(str(tok)))
    base = pathlib.Path(os.path.realpath(cwd))
    at = p if p.is_absolute() else base / p
    try: rel = pathlib.Path(os.path.abspath(at)).relative_to(os.path.realpath(top))
    except (OSError, ValueError): return ()
    return (rel.as_posix(), at) if str(rel) not in ("", ".") else ()


def input_file_warnings(cwd, text):
    """Warnings for test files missing even in the brief's named commits and branches, and existing untracked inputs."""
    if not (top := git_text(cwd, "rev-parse", "--show-toplevel")): return []
    tracked = set(git_text(top, "ls-files").splitlines())
    requested = {pair[0] for x in requested_files(text, include_paths=False) if (pair := _rel_in(cwd, top, x))}
    shas = [x for x in dict.fromkeys(re.findall(r"(?<![\w/])[0-9a-f]{7,40}(?!\w)", text or "")) if git_text(top, "cat-file", "-t", x) == "commit"]
    local = _brief.named_branches(text)
    local += [b for b in git_text(top, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
              if b and re.search(rf"(?<![\w/.-])(?:refs/heads/)?{re.escape(b)}(?![\w/-]|\.\w|\.\.)", text or "")]
    shas.extend(tip for branch in dict.fromkeys(local)
                if (tip := git_text(top, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")))
    out = []
    for tok in sorted(_brief._file_tokens(text)):
        if not (pair := _rel_in(cwd, top, tok)) or pair[0] in requested: continue
        rel, at = pair
        exists, bare = at.exists(), "/" not in str(tok)
        name = rel.rsplit("/", 1)[-1]
        tracked_hit = rel in tracked or bare and any(x.endswith("/" + name) for x in tracked)
        def in_commit(sha):
            if git_output(top, "cat-file", "-e", f"{sha}:{rel}")[0] == 0: return True
            return bare and any(x.endswith("/" + name) for x in git_text(top, "ls-tree", "-r", "--name-only", sha).splitlines())
        if re.search(r"(^|/)test_[^/]*\.py$", rel) and not exists and not tracked_hit and not any(in_commit(sha) for sha in shas):
            out.append(f"warning: {rel} named in the brief does not exist in {cwd}")
        elif exists and rel not in tracked:
            out.append(f"warning: {rel} exists in the checkout but is untracked; a worktree will not have it")
    return out


def job_report_files(repo, branch, main, requested=()):
    """Root-level or dated job report files the branch adds against main, none the brief explicitly asked for.
    Only added paths: an existing report on main is never deleted by dropping the branch's copy."""
    rc, out = git_output(repo, "diff", "--no-renames", "--name-only", "--diff-filter=A", f"{main}...{branch}")
    files = [] if rc else [f for f in out.splitlines() if f]
    req = {_rel(p) for p in requested}
    return [f for f in files if JOB_REPORT.search(f) and f not in req]


def report_only_branch(repo, branch, main, report_file=None, requested=()):
    """True when the branch's diff against main changes only report/notes files, none of them explicitly requested by the brief."""
    files = _changed_files(repo, branch, main)
    req = {_rel(p) for p in requested}
    return bool(files) and all((report_file or REPORT_FILE).search(f) for f in files) and not any(f in req for f in files)


@functools.lru_cache(maxsize=256)
def main_identities(repo, main_sha):
    """(author time, subject) of every commit on main: a port keeps both while its patch may differ."""
    rc, out = git_output(repo, "log", "--format=%at %s", main_sha, timeout=60, errors="replace")
    return None if rc else {tuple(l.split(" ", 1)) for l in out.splitlines() if " " in l}


def report_only_or_empty(repo, branch, main, report_file=None, requested=()):
    """True when the branch's diff against main is empty or changes only report/notes files, none explicitly requested by the brief."""
    files = _changed_files(repo, branch, main)
    req = {_rel(p) for p in requested}
    return files is not None and (not files or (all((report_file or REPORT_FILE).search(f) for f in files) and not any(f in req for f in files)))


def run_git(repo_dir, *args, input=None, env=None, timeout=None, text=True, errors=None, config=(), stdin=None):
    """Run git in repo_dir (config: -c entries; input/stdin; text=False keeps bytes); None when it cannot run."""
    kw = {"text": text, "check": False}
    if errors is not None: kw["errors"] = errors
    if timeout is not None: kw["timeout"] = timeout
    if env is not None: kw["env"] = env
    if input is not None: kw["input"] = input
    elif stdin is not None: kw["stdin"] = stdin
    try: return git_process(repo_dir, *args, config=config, **kw)
    except (OSError, ValueError, subprocess.TimeoutExpired): return None


def git_output(repo_dir, *args, timeout=None, errors=None, config=(), strip=True, stdin=subprocess.DEVNULL, text=True):
    """(returncode, stdout) of one git command; (124, '') when it cannot run. text=False keeps a carriage return as it is instead of a line end."""
    done = run_git(repo_dir, *args, timeout=timeout, errors=errors, config=config, stdin=stdin, text=text)
    if done is None: return 124, ""
    out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
    return done.returncode, out.strip() if strip else out


def git_text(repo_dir, *args, timeout=None, errors=None, config=(), failure=""):
    """stdout.strip() when git succeeds, else failure."""
    done = run_git(repo_dir, *args, timeout=timeout, errors=errors, config=config, stdin=subprocess.DEVNULL)
    if done is None or done.returncode != 0: return failure
    out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
    return out.strip()


def run_rc(repo_dir, *args, timeout=900, config=(), unavailable="git unavailable or timed out"):
    """(returncode, stdout+stderr stripped) of one git command; (124, unavailable) when it cannot run."""
    r = run_git(repo_dir, *args, timeout=timeout, config=config)
    if r is None: return 124, unavailable
    return r.returncode, (r.stdout + r.stderr).strip()


def json_read(path, default=None):
    """JSON from path, or default when it is missing, unreadable, invalid or null."""
    try: value = json.loads(pathlib.Path(path).read_text(errors="replace"))
    except (OSError, ValueError, UnicodeDecodeError): return default
    return default if value is None else value


def json_write(path, data):
    """Write data as indented sorted JSON atomically."""
    p = pathlib.Path(path)
    tmp = p.with_name(f"{p.name}.{os.getpid()}-{threading.get_ident()}.tmp")   # two writers never share one
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, p)


def train_path(root):
    """Path of the merge train's state file."""
    return pathlib.Path(root) / "train.json"


def train_rows(root):
    """The branches map of a state root's train.json, or {}."""
    raw = json_read(train_path(root), {})
    rows = raw.get("branches") if isinstance(raw, dict) else None
    return rows if isinstance(rows, dict) else {}


def line_rows(path):
    """Split lines of a state file on tabs; a missing file is no rows."""
    try: lines = pathlib.Path(path).read_text(errors="replace").splitlines()
    except OSError: return []
    return [line.split("\t") for line in lines]


def tsv_rows(path):
    """Non-blank, non-comment tab-separated rows of a state file."""
    try: lines = pathlib.Path(path).read_text(errors="replace").splitlines()
    except OSError: return []
    return [cells for line in lines if line.strip() and not line.lstrip().startswith("#") for cells in [line.split("\t")]]


def ready_path(root):
    """Path of LAND_READY.tsv, the branches waiting to land."""
    return pathlib.Path(root) / "LAND_READY.tsv"


def ready_rows(root):
    """LAND_READY.tsv rows as cells."""
    return line_rows(ready_path(root))


def ready_branches(root, repo=None):
    """Branches named in LAND_READY.tsv for this repo (any verdict, repo matched by basename/path when given)."""
    keys, rp, out = ({pathlib.Path(repo).name, os.path.realpath(str(repo)), str(repo)} if repo else set()), (os.path.realpath(str(repo)) if repo else ""), set()
    for c in ready_rows(root):
        if not c or not c[0].strip(): continue
        if len(c) > 1 and c[1].strip().startswith("lane/"):
            br, labels = c[1].strip(), {x.strip() for x in (c[0], c[7] if len(c) > 7 else "") if x.strip()}
        elif c[0].strip().startswith("lane/"): br, labels = c[0].strip(), set()
        else: continue
        if not repo or not labels or labels & keys or any(os.path.isabs(x) and os.path.realpath(x) == rp for x in labels): out.add(br)
    return out


def ready_set(root):
    """Branches whose LAND_READY.tsv state column is READY."""
    return {c[1] for c in ready_rows(root) if len(c) > 5 and c[5] == "READY"}


def ready_count(root):
    return sum(1 for c in ready_rows(root) if c[5:6] == ["READY"])


def checked_out(repo):
    """{branch: (worktree path, is the main checkout)}; a worktree stopped mid-rebase still holds its branch."""
    rc, text = git_output(repo, "worktree", "list", "--porcelain", timeout=60, errors="replace")
    out, path, n = {}, "", 0
    for line in (text if rc == 0 else "").splitlines():
        if line.startswith("worktree "): path, n = line[9:], n + 1
        elif line.startswith("branch refs/heads/"): out[line[18:]] = (path, n == 1)
        elif line == "detached":
            rc2, gitdir = git_output(path, "rev-parse", "--absolute-git-dir", timeout=60, errors="replace")
            if rc2: continue
            for d in ("rebase-merge", "rebase-apply"):
                try: out[(pathlib.Path(gitdir) / d / "head-name").read_text().strip().removeprefix("refs/heads/")] = (path, n == 1)
                except (OSError, TypeError): pass
    return out


def merge_tree(repo, main, other, base=None, messages=True, timeout=60, fail=124):
    """(returncode, stdout) of git merge-tree --write-tree; fail when git cannot run."""
    r = run_git(repo, "merge-tree", "--write-tree", *([] if messages else ["--no-messages"]),
                *([f"--merge-base={base}"] if base else []), main, other, timeout=timeout, errors="replace")
    return (fail, "") if r is None else (r.returncode, (r.stdout or "").strip())


def is_ancestor(repo, commit, ref):
    done = _git(repo, "merge-base", "--is-ancestor", commit, ref)
    return done is not None and done.returncode == 0


def brief_text(root, stem, dirs=("done", "queue", "taken", "queue-parked"), limit=None):
    """The first brief file named stem in dirs, else ''; the reader lives in core.brief."""
    return _brief.brief_text(root, stem, dirs=dirs, limit=limit)


def _git(repo_dir, *args, stdin=None):
    """Run one git command in repo_dir. None when git cannot be started."""
    return run_git(repo_dir, *args, input=stdin)


def _rev(repo_dir, ref):
    """The commit a ref names, or None."""
    name = str(ref or "").strip()
    if not name or name.startswith("-"): return None
    return git_text(repo_dir, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}", failure=None) or None


def _short_ref(name):
    """lane/x from refs/heads/lane/x; anything else trimmed as given."""
    text = str(name or "").strip()
    while text.startswith("refs/heads/"):
        text = text[len("refs/heads/"):]
    return text


def load_undo_blocklist(path):
    """Branch names in an UNDO_BRANCHES file (one per line, first token); blank/# lines ignored, missing file empty."""
    names = set()
    if not path: return names
    try: text = pathlib.Path(path).expanduser().read_text()
    except (OSError, UnicodeDecodeError): return names
    for line in text.splitlines():
        line = line.strip().lstrip("-*+ ").strip()
        if not line or line.startswith("#"): continue
        if hits := re.findall(r"((?:refs/heads/)?lane/[A-Za-z0-9._/-]+)", line):
            names.update(hit.rstrip("`'\"*,;):") for hit in hits); continue
        token = line.split()[0].strip("`'\"*,;")
        if token and not token.startswith("#"): names.add(token)
    return names


def is_blocked_undo(branch, blocklist):
    """True when branch is a damaged branch that must never land; both sides compare as short branch names."""
    want = _short_ref(branch)
    return bool(want) and want in {_short_ref(name) for name in blocklist or ()}


def _ref_ok(repo_dir, ref):
    done = _git(repo_dir, "check-ref-format", ref)
    return done is not None and done.returncode == 0


def archive_branch(repo_dir, branch, *, reason, archive_prefix="refs/archive/",
                   archive_ref=None, expected_sha=None):
    """Move refs/heads/<branch> to <archive_prefix><branch> in one update-ref transaction; True when moved.
    The commit stays reachable; an archive ref at another commit is never clobbered."""
    name = _short_ref(branch)
    if not name or name.startswith("-"): return False
    src, dst = f"refs/heads/{name}", archive_ref or f"{str(archive_prefix).rstrip('/')}/{name}"
    if not (_ref_ok(repo_dir, src) and _ref_ok(repo_dir, dst)): return False
    sha = _rev(repo_dir, src)
    old = _rev(repo_dir, dst)
    if not sha or (expected_sha and sha != expected_sha) or (old is not None and old != sha): return False
    script = (f"update {dst} {sha} {old}\n" if old else f"create {dst} {sha}\n") + f"delete {src} {sha}\n"
    done = _git(repo_dir, "update-ref", "-m", "archive: " + (" ".join(str(reason or "").split()) or "no reason given"), "--stdin", stdin=script)
    return done is not None and done.returncode == 0


_COPY_PREFIX = re.compile(r"^(?:rv\d*|rvb|rbb?|resb?)-")
_COPY_END = re.compile(r"-(?:swarm|train|rs)$")
_COPY_CHAIN = re.compile(r"-(?:cont|retry|rq\d*|again\d*)$")
_DASH_RUN = re.compile(r"-{2,}")
_RES_PREFIX = re.compile(r"^(?:res-)+")
_RESOLVER_PREFIX = re.compile(r"^(?:rv\d*|resb|rbb|rb|req)-")


def norm_tid(tid):
    """A job or branch id with runs of dashes collapsed: intake refuses '--' in an id."""
    return _DASH_RUN.sub("-", str(tid or ""))


def resolver_name_tid(tid):
    """The tid part of a res- resolver id: repeated res- prefixes and dash runs normalised, never '--'."""
    return norm_tid(_RES_PREFIX.sub("", str(tid or "")))


def resolver_tid(rid):
    """The job id a resolver id names, using the same normalisation as branch._resolver_id."""
    t = norm_tid(rid)
    if t.startswith("res-"): return resolver_name_tid(t)
    return norm_tid(_RESOLVER_PREFIX.sub("", t))


def branch_family(name):
    """The task a branch is a copy of: lane/, rv/rvb/rb/rbb/res/resb, -swarm/-train/-rs, -cont/-again/-retry/-rq removed."""
    text = _short_ref(name).removeprefix("lane/")
    while True:
        before = text
        text = _COPY_CHAIN.sub("", _COPY_END.sub("", _COPY_PREFIX.sub("", text)))
        if text == before: return norm_tid(text)


_branch_core = branch_family


def sibling_branches(all_branches, target_id):
    """Every copy of target_id's family, in the order given, without duplicates or target_id itself."""
    core = _branch_core(target_id)
    if not core: return []
    out, seen = [], set()
    for branch in all_branches:
        if branch != target_id and branch not in seen and _branch_core(branch) == core: out.append(branch)
        seen.add(branch)
    return out
