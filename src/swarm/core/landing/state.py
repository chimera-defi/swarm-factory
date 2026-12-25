"""Landing state: one git/state access layer, the undo blocklist, branch family names and non-destructive archival."""

import json
import os
import pathlib
import re
import subprocess
import threading

__all__ = [
    "archive_branch",
    "branch_family",
    "git_output",
    "git_text",
    "is_blocked_undo",
    "json_read",
    "json_write",
    "load_undo_blocklist",
    "run_git",
    "sibling_branches",
    "UNDO_FILENAME",
]

UNDO_FILENAME = "reports/UNDO_BRANCHES_1223.txt"
OPERATIONAL = re.compile(r"(rv\d?|rvb|res|resb|rb|rbb|land|prep-land|train)-")   # jobs that review, rebase or land another job's work


def run_git(repo_dir, *args, input=None, env=None, timeout=None, text=True, errors=None, config=(), stdin=None):
    """Run git in repo_dir (config: -c entries; input/stdin; text=False keeps bytes); None when it cannot run."""
    cmd = ["git", *(x for c in config for x in ("-c", c)), "-C", str(repo_dir), *args]
    kw = {"capture_output": True, "text": text, "check": False}
    if errors is not None: kw["errors"] = errors
    if timeout is not None: kw["timeout"] = timeout
    if env is not None: kw["env"] = env
    if input is not None: kw["input"] = input
    elif stdin is not None: kw["stdin"] = stdin
    try: return subprocess.run(cmd, **kw)
    except (OSError, ValueError, subprocess.TimeoutExpired): return None


def git_output(repo_dir, *args, timeout=None, errors=None, config=(), strip=True, stdin=subprocess.DEVNULL):
    """(returncode, stdout) of one git command; (124, '') when it cannot run."""
    done = run_git(repo_dir, *args, timeout=timeout, errors=errors, config=config, stdin=stdin)
    if done is None: return 124, ""
    out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
    return done.returncode, out.strip() if strip else out


def git_text(repo_dir, *args, timeout=None, errors=None, config=(), failure=""):
    """stdout.strip() when git succeeds, else failure."""
    done = run_git(repo_dir, *args, timeout=timeout, errors=errors, config=config, stdin=subprocess.DEVNULL)
    if done is None or done.returncode != 0: return failure
    out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
    return out.strip()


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


def train_rows(root):
    """The branches map of a state root's train.json, or {}."""
    raw = json_read(pathlib.Path(root) / "train.json", {})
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


def ready_rows(root):
    """LAND_READY.tsv rows as cells."""
    return line_rows(pathlib.Path(root) / "LAND_READY.tsv")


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
    """The first brief file named stem in dirs, else ''."""
    for d in dirs:
        p = pathlib.Path(root) / d / f"{stem}.md"
        if p.exists():
            try: return p.read_text(errors="replace")[:limit] if limit else p.read_text(errors="replace")
            except OSError: pass
    return ""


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


def branch_family(name):
    """The task a branch is a copy of: lane/, rv/rvb/rb/rbb/res/resb, -swarm/-train/-rs, -cont/-again/-retry/-rq removed."""
    text = _short_ref(name).removeprefix("lane/")
    while True:
        before = text
        text = _COPY_CHAIN.sub("", _COPY_END.sub("", _COPY_PREFIX.sub("", text)))
        if text == before: return text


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
