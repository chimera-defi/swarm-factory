"""Worktree, scratch, stale-log and leftover cleanup for the ops loop."""
from __future__ import annotations
import logging

import contextlib
import datetime as dt
import fcntl
import fnmatch
import gzip
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import time

from swarm.core import config as _config
from swarm.core import history, idle, settings, tmp_scan

MARK = {".venv": ("pyvenv.cfg",), "target": ("CACHEDIR.TAG", ".rustc_info.json")}
REGEN = {"node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"} | set(MARK)
GIB = 1024 ** 3
ARCHIVE_MAX = 50 * 1024 * 1024
STEP_LOG_S = 5   # a tidy step over this many seconds (wall or CPU) logs its time in OPS_LOOP.log


@contextlib.contextmanager
def _step_log(env, name):
    """Time one tidy step wall and CPU seconds (self plus waited children) and log it when over STEP_LOG_S."""
    wall, cpu = time.monotonic(), sum(os.times()[:4])
    try:
        yield
    finally:
        took, cpu_s = time.monotonic() - wall, sum(os.times()[:4]) - cpu
        if took > STEP_LOG_S or cpu_s > STEP_LOG_S:
            try: env.log_line("tidy", f"tidy step {name} took {took:.1f}s cpu {cpu_s:.1f}s")
            except Exception as exc: logging.getLogger(__name__).debug("tidy step log failed: %s", type(exc).__name__)
# ---- 8a tidy: worktrees, declared scratch paths, old out logs and leftovers; disk guard halves age limits
SWEEP_EVERY, TIDY_PRESSURE_MIN = 3600, 20 * 60
TMP = os.path.realpath("/tmp")
OWN_TMP_GLOBS = ("swarm-*", ".spawn-*-*", "campaign-plan-*", "sw-check-base-*", "boxrefs-*", "snap-[0-9]*-*")   # what the swarm itself creates; anything else is listed in tidy.tmp_globs
_MKDTEMP = re.compile(r"tmp[a-z0-9_]{8}")   # Python's default name says nothing about who made it


def _tmp_kind(name, p, extra):
    """own, listed (a tidy.tmp_globs pattern; what follows a / must exist inside), unsigned (listed under a name any program uses) or None."""
    if any(fnmatch.fnmatchcase(name, g) for g in OWN_TMP_GLOBS): return "own"
    kind = None
    for g, _, inside in (g.partition("/") for g in extra):
        if not fnmatch.fnmatchcase(name, g): continue
        if inside and not os.path.lexists(os.path.join(p, inside)): continue
        if inside or not _MKDTEMP.fullmatch(name): return "listed"
        kind = "unsigned"
    return kind


PROVEN = "tidy_proven.json"   # {"proven": {repo: {branch: tip}}, "base": {repo: base head}} with landing proof
PROVEN_BASE = "tidy_proven_base.json"   # {repo: base head} stamp: a cached positive holds only while it is unchanged
ARCHIVE_DIRS = ("queue-parked", "queue-rejected")


def tidy_conf(conf=None, env=None):
    base = {k: settings.SETTINGS["tidy." + k][0] for k in ("out_days", "archive_days", "min_free_pct", "min_free_gb", "work_max_gb", "roots", "load_max", "tmp_globs", "tmp_dirs", "archive_dirs", "idle_tmp_days", "box_env")}
    if conf is None:
        try: r = env.load_routing(); conf = r.get("tidy", {}) if isinstance(r, dict) else {}
        except (Exception, SystemExit): conf = {}
    if isinstance(conf, dict):
        for k in base:
            if conf.get(k) is not None: base[k] = conf[k]
    return base


@contextlib.contextmanager
def _zstd(*args, **pipes):
    """The zstd command as a pipe; a non-zero exit raises, so a cut-off archive never counts as good."""
    with subprocess.Popen(["zstd", "-q", *map(str, args)], **pipes) as pr:
        yield pr.stdin or pr.stdout
        if pr.stdin: pr.stdin.close()
        else: pr.stdout.read()   # drain the tar padding, or zstd dies on a closed pipe
    if pr.returncode: raise OSError(f"zstd exit {pr.returncode}")


def _archive_names(path):
    with _zstd("-dc", path, stdout=subprocess.PIPE) as zr, tarfile.open(fileobj=zr, mode="r|") as tf:
        return {m.name for m in tf}


def _pack_out_archive(out, day, paths):
    """Pack out files into archive/YYYY-MM-DD.tar.zst, verify every source file is listed, then keep the archive."""
    adir = out / "archive"
    dest = adir / f"{day}.tar.zst"
    tmp = adir / f".{day}.{os.getpid()}.tmp"
    try:
        adir.mkdir(parents=True, exist_ok=True)
        want = set()
        with _zstd("-f", "-o", tmp, stdin=subprocess.PIPE) as zw, tarfile.open(fileobj=zw, mode="w|") as tf:
            if dest.is_file() and not dest.is_symlink():
                with _zstd("-dc", dest, stdout=subprocess.PIPE) as zr, tarfile.open(fileobj=zr, mode="r|") as old:
                    for m in old:
                        want.add(m.name)
                        tf.addfile(m, old.extractfile(m) if m.isfile() else None)
            for p in paths:
                tf.add(p, arcname=p.relative_to(out).as_posix(), recursive=True)
        for p in paths:
            if p.is_dir() and not p.is_symlink():
                want |= {f.relative_to(out).as_posix() for f in p.rglob("*") if f.is_file() and not f.is_symlink()}
            else: want.add(p.relative_to(out).as_posix())
        if not want <= _archive_names(tmp): raise OSError("archive listing is missing files")
        os.replace(tmp, dest)
        return True
    except Exception:
        try: tmp.unlink()
        except OSError: pass
        return False


def _inside(p, root):
    try: return os.path.commonpath([p, root]) == root and p != root
    except ValueError: return False


def tidy_roots(conf, env=None):
    raw = [str(env.root / "work"), str(env.root / "out")] + [str(x) for x in conf.get("roots", [])]
    out = []
    for r in raw:
        rp = os.path.expanduser(r)
        if any(c in rp for c in "*?["):
            pp = pathlib.Path(rp); out += [os.path.realpath(x) for x in pp.parent.glob(pp.name)]
        else: out.append(os.path.realpath(rp))
    return list(dict.fromkeys(out))


def tidy_safe(path, roots, known_repos, env=None):
    s = str(path).strip()
    if not s or not os.path.isabs(s): return None, "not absolute"
    if any(c in s for c in "*?["): return None, "glob refused"
    if "\x00" in s: return None, "bad path"
    ap = os.path.abspath(s)
    if os.path.islink(ap): return (ap, "") if any(_inside(ap, r) for r in roots) else (None, "outside tidy roots")
    rp = os.path.realpath(ap)
    if not any(_inside(rp, r) for r in roots): return None, "outside tidy roots"
    if rp in known_repos or any(_inside(r, rp) for r in known_repos): return None, "repo main checkout"
    wroot, oroot = os.path.realpath(str(env.root / "work")) + os.sep, os.path.realpath(str(env.root / "out")) + os.sep
    if os.path.isdir(ap) and os.path.isdir(os.path.join(ap, ".git")) and not rp.startswith((wroot, oroot)): return None, "repo main checkout"
    if os.path.isfile(os.path.join(ap, ".git")): return None, "worktree"
    return ap, ""


def _brief_archive(p, root, mtime):
    """Gzip a brief's text to root/archive/briefs/YYYY-MM/<stem>.md.gz (month from its mtime), mode 0600, temp then rename;
    a name already taken by another file gets a numeric suffix. The destination path, or None when archiving failed."""
    try:
        data = p.read_bytes()
    except OSError:
        return None
    try:
        month = dt.datetime.fromtimestamp(mtime, dt.timezone.utc).strftime("%Y-%m")
        adir = pathlib.Path(root) / "archive" / "briefs" / month
        adir.mkdir(parents=True, exist_ok=True)
        stem = p.name[:-3] if p.name.endswith(".md") else p.name
        dest = adir / f"{stem}.md.gz"
        n = 0
        while dest.exists() or dest.is_symlink():
            n += 1
            dest = adir / f"{stem}-{n}.md.gz"
        tmp = adir / f".{dest.name}.{os.getpid()}.tmp"
        try:
            with open(tmp, "wb") as fh:
                with gzip.GzipFile(fileobj=fh, mode="wb", mtime=int(mtime)) as gz:
                    gz.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
        except OSError:
            try: tmp.unlink()
            except OSError: pass
            return None
        return str(dest) if os.path.isfile(dest) else None
    except OSError:
        return None


def tidy_briefs(env=None):
    out = {}
    try: dirs = [d for d in env.root.iterdir() if d.is_dir() and not d.is_symlink() and (d.name.startswith("queue-") or d.name == "parked" or d.name.startswith("parked-"))]
    except OSError: dirs = []
    for base in [env.root / "queue", env.root / "taken", env.root / "done", *dirs]:
        if not base.is_dir() or base.is_symlink(): continue
        for f in sorted(base.glob("*.md")):
            if f.is_symlink() or not f.is_file(): continue
            rec = out.setdefault(f.stem, {"cwd": "", "decls": []})
            for line in env.read(f).splitlines():
                m = re.match(r"^(cwd|consumes|scratch):[ \t]*(.+?)[ \t]*$", line)
                if not m: continue
                if m[1] == "cwd": rec["cwd"] = os.path.expanduser(m[2])
                else: rec["decls"].append((m[1], m[2]))
    return out


def tidy_statuses(env=None):
    rows, fails = {}, set()
    for r in history.rows(env.status_file(env.root)):
        if r.job_id != "-":
            rows[r.job_id] = r.cells
            if r.status.startswith("fail"): fails.add(r.job_id)
    return rows, fails


def tidy_base(repo, env=None, cache=None):
    key = ("base", repo)
    if cache is not None and key in cache: return cache[key]
    out = None
    for ref in ("main", "master", "origin/main", "origin/master"):
        if env.gq(repo, "rev-parse", "--verify", "-q", ref) is not None: out = ref; break
    if cache is not None: cache[key] = out
    return out


def tidy_merged(repo, base, env=None):
    """{branch: tip} inside base: raw candidates, never proof by itself."""
    if not base: return {}
    return dict(x.split(" ", 1) for x in (env.gq(repo, "for-each-ref", f"--merged={base}", "--format=%(refname:lstrip=2) %(objectname)", "refs/heads", "refs/archive/lane") or "").splitlines())


PROOF_NEG = "tidy_proofs.json"   # {key: {"ok": false, "how": str}} of not-landed proofs, keyed repo\tbranch\ttip\tbase head
PROOF_NEG_KEEP = 32768
FACTS = "tidy_facts.json"   # immutable git facts: ahead\trepo\tbase head\thead and ct\tcommit
FACTS_KEEP = 65536
_FACTS = None
_FACTS_DIRTY = {}


def _facts(env):
    global _FACTS
    root = os.path.realpath(str(env.root))
    if _FACTS is None or root not in _FACTS:
        try: got = json.loads(env.read(env.root / FACTS) or "{}")
        except ValueError: got = {}
        if _FACTS is None: _FACTS = {}
        _FACTS[root] = {k: v for k, v in got.items() if isinstance(v, int)} if isinstance(got, dict) else {}
    return _FACTS[root]


def _fact_note(env, key, value):
    got = _facts(env)
    if got.get(key) == value: return
    got[key] = value
    while len(got) > FACTS_KEEP: got.pop(next(iter(got)))
    _FACTS_DIRTY[os.path.realpath(str(env.root))] = True


def _facts_flush(env):
    root = os.path.realpath(str(env.root))
    if not _FACTS_DIRTY.get(root): return
    data = (_FACTS or {}).get(root) or {}
    p = env.root / FACTS
    try:
        tmp = p.with_name("." + p.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, p)
    except OSError: pass
    _FACTS_DIRTY[root] = False




_NEG = None   # per root: {root: {key: {"ok": false, "how": str}}}
_NEG_DIRTY = {}


def _proof_neg(env):
    global _NEG
    root = os.path.realpath(str(env.root))
    if _NEG is None or root not in _NEG:
        try: got = json.loads(env.read(env.root / PROOF_NEG) or "{}")
        except ValueError: got = {}
        if _NEG is None: _NEG = {}
        _NEG[root] = got if isinstance(got, dict) else {}
    return _NEG[root]


def _proof_neg_flush(env):
    global _NEG_DIRTY
    root = os.path.realpath(str(env.root))
    if not _NEG_DIRTY.get(root): return
    data = (_NEG or {}).get(root) or {}
    p = env.root / PROOF_NEG
    try:
        tmp = p.with_name("." + p.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, p)
    except OSError: pass
    _NEG_DIRTY[root] = False


def _branch_tip(repo, branch, env, cache=None):
    """The commit the branch names, heads first then its archive ref; '' when it names none."""
    from swarm.core.landing import proof as _lp
    ref = branch if str(branch).startswith("refs/") else (_lp.lane_ref(repo, branch) or branch)
    tk = ("tip", repo, branch)
    if cache is not None and tk in cache: return cache[tk]
    tip = ""
    view = _lp._PASS_REFS.get()
    if view is not None:
        got = view.rev(repo, ref)
        if isinstance(got, str) and got: tip = got
    if not tip and hasattr(env, "gq"):
        tip = (env.gq(repo, "rev-parse", "--verify", "-q", ref) or "").strip()
    if cache is not None: cache[tk] = tip
    return tip


def _landed_proof(repo, branch, base=None, statuses=None, env=None, cache=None):
    """(ok, how) from the injected landed proof only: never the landed ledger or branch --merged alone.
    A not-landed result is cached by repo, branch, tip and base head: the same heads re-prove nothing, a moved branch
    head or base head recomputes (and overwrites) it."""
    base = base or tidy_base(repo, env, cache)
    if not base: return False, "no base"
    tip, base_head = _branch_tip(repo, branch, env, cache), ""
    bhk = ("basehead", repo, base)
    if cache is not None and bhk in cache: base_head = cache[bhk]
    elif hasattr(env, "gq"):
        base_head = (env.gq(repo, "rev-parse", base) or "").strip()
        if cache is not None: cache[bhk] = base_head
    if tip and base_head:
        key = "\t".join((os.path.realpath(str(repo)), str(branch), tip, base_head))
        neg = _proof_neg(env)
        if key in neg:
            got = neg[key]
            if isinstance(got, dict) and got.get("ok") is False:
                return False, str(got.get("how") or "")
    ok, how = env.landed_proof(repo, branch, base, status_file=env.status_file(env.root))
    if not ok and tip and base_head:
        neg = _proof_neg(env)
        if neg.get(key, {}).get("ok") is not False:
            neg[key] = {"ok": False, "how": str(how or "")}
            global _NEG_DIRTY
            _NEG_DIRTY[os.path.realpath(str(env.root))] = True
            while len(neg) > PROOF_NEG_KEEP: neg.pop(next(iter(neg)))
    return ok, how


def _tidy_candidates(repo, base, cache=None, env=None):
    key = ("merged", repo, base)
    if cache is not None and key in cache: return cache[key]
    m = tidy_merged(repo, base, env)
    if cache is not None: cache[key] = m
    return m


def _tidy_statuses(cache=None, env=None):
    if cache is not None and "statuses" in cache: return cache["statuses"]
    st, _ = tidy_statuses(env)
    if cache is not None: cache["statuses"] = st
    return st


def _tidy_proof(repo, branch, base=None, statuses=None, cache=None, env=None):
    base = base or tidy_base(repo, env, cache)
    if not branch or not base: return False
    key = ("proof", repo, base, branch)
    if cache is not None and key in cache: return cache[key]
    ok, how = _landed_proof(repo, branch, base, statuses if statuses is not None else _tidy_statuses(cache, env), env, cache)
    if cache is not None:
        cache[key] = ok
        cache[("proofhow", repo, base, branch)] = how
    return ok


def tidy_picked(d, base, env=None, fact_key=""):
    """True when every commit ahead of base is patch-equivalent on it; a merge commit has no patch id, so it never is."""
    if fact_key and fact_key in _facts(env): return bool(_facts(env)[fact_key])
    if not base: return False
    cnt = env.gq(d, "rev-list", "--merges", "--count", f"{base}..HEAD")
    if (cnt or "").strip() != "0":
        if fact_key and cnt and cnt.strip().isdigit(): _fact_note(env, fact_key, 0)
        return False
    raw = env.gq(d, "cherry", base, "HEAD")
    lines = [x for x in (raw or "").splitlines() if x]
    picked = bool(lines) and all(x.startswith("- ") for x in lines)
    if fact_key and raw is not None: _fact_note(env, fact_key, int(picked))
    return picked


def _picked_fact_key(info, cache):
    """The immutable cache key of one worktree HEAD's patch-equivalence answer, or '' when either exact head is unknown."""
    if cache is None: return ""
    repo, base, head = str(info.get("repo") or ""), str(info.get("base") or ""), str(info.get("head") or "")
    base_head = str(cache.get(("basehead", repo, base)) or "")
    if re.fullmatch(r"[0-9a-f]{40,64}", base_head) and re.fullmatch(r"[0-9a-f]{40,64}", head):
        return "\t".join(("picked", os.path.realpath(repo), base_head, head))
    return ""


def tidy_changes(d, env=None):
    """(bad, ignored, regen): tracked changes, ignored non-regenerable paths, regenerable dirs."""
    st = env.gq(d, "status", "--porcelain", "-z", "--ignored=traditional")
    if st is None: st = env.gq(d, "status", "--porcelain", "-z", "--ignored")
    if st is None: return True, [], []
    bad, ignored, regen = False, [], []
    for x in st.split("\0")[:-1]:   # -z: real names, unquoted
        if not x.startswith("!! "): bad = True; continue
        e = x[3:].rstrip("/"); parts = e.split("/"); is_regen = False
        for i, part in enumerate(parts):
            if part not in REGEN: continue
            dp = os.path.join(d, *parts[:i + 1])
            if not os.path.isdir(dp) or os.path.islink(dp) or os.path.realpath(dp) != dp: continue
            need = MARK.get(part, ())
            if not need or any(os.path.isfile(os.path.join(dp, m)) and not os.path.islink(os.path.join(dp, m)) for m in need):
                is_regen = True; break
        (regen if is_regen else ignored).append(e)
    return bad, ignored, regen


def _git_fast(path):
    """(top, gitdir, common gitdir) read from .git itself, or None when its shape is not plain enough."""
    try:
        cur = os.path.realpath(str(path))
        if not os.path.isdir(cur): return None
        while True:
            dot = os.path.join(cur, ".git")
            if os.path.lexists(dot): break
            parent = os.path.dirname(cur)
            if parent == cur: return None
            cur = parent
        if os.path.isdir(dot):
            gitdir = os.path.realpath(dot)
            return cur, gitdir, gitdir
        if not os.path.isfile(dot): return None
        with open(dot, encoding="utf-8", errors="replace") as fh:
            line = fh.readline(4096).strip()
        kind, sep, raw = line.partition(":")
        if kind != "gitdir" or not sep or not raw.strip(): return None
        raw = raw.strip()
        gitdir = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(cur, raw))
        if not os.path.isdir(gitdir): return None
        common = gitdir
        try:
            rel = pathlib.Path(gitdir, "commondir").read_text(errors="replace").strip()
            if rel:
                common = os.path.realpath(os.path.join(gitdir, rel))
                if not os.path.isdir(common): return None
        except OSError: pass
        return cur, gitdir, common
    except OSError:
        return None


def _head_file(gitdir):
    try: head = pathlib.Path(gitdir, "HEAD").read_text(errors="replace").strip()
    except OSError: return "", ""
    if head.startswith("ref:"):
        return head[4:].strip(), ""
    return "", head if re.fullmatch(r"[0-9a-f]{40,64}", head) else ""


def _pass_ref_sha(repo, ref, env):
    from swarm.core.landing import proof as _lp
    view = _lp._PASS_REFS.get()
    got = view.rev(repo, ref) if view is not None else None
    if isinstance(got, str) and got: return got
    return (env.gq(repo, "rev-parse", "--verify", "-q", ref) or "").strip() if hasattr(env, "gq") else ""


def tidy_wt(d, cache=None, env=None, scan=True):
    p = os.path.realpath(d)
    if cache is not None and ("wt", p) in cache:
        got = cache[("wt", p)]
        if got is not None and scan and not got.get("scanned"): tidy_scan_wt(p, got, env)
        return got
    fast = _git_fast(d)
    ck = ("common", p)
    if cache is not None and ck in cache: common = cache[ck]
    else:
        common = fast[2] if fast else env.gq(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if cache is not None: cache[ck] = common
    top = fast[0] if fast else env.gq(d, "rev-parse", "--show-toplevel")
    if not top or not common or os.path.realpath(str(top).strip()) != p:
        if cache is not None: cache[("wt", p)] = None
        return None
    repo = os.path.dirname(str(common).strip())
    gitdir = fast[1] if fast else (env.gq(d, "rev-parse", "--absolute-git-dir") or "").strip()
    busy = bool(gitdir) and any(os.path.exists(os.path.join(gitdir, f)) for f in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"))
    base, ahead = tidy_base(repo, env, cache), None
    ref, head = _head_file(gitdir) if gitdir else ("", "")
    branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ""
    if ref and branch: head = _pass_ref_sha(repo, ref, env)
    if not branch: branch = (env.gq(d, "symbolic-ref", "-q", "--short", "HEAD") or "").strip()
    if not head: head = (env.gq(d, "rev-parse", "HEAD") or "").strip()
    if base:
        ak = ("ahead", p, base, head)
        if cache is not None and ak in cache: ahead = cache[ak]
        else:
            bhk = ("basehead", repo, base)
            if cache is not None and bhk in cache: base_head = cache[bhk]
            else:
                base_head = (env.gq(d, "rev-parse", base) or "").strip()
                if cache is not None: cache[bhk] = base_head
            fk = ""
            if re.fullmatch(r"[0-9a-f]{40,64}", base_head or "") and re.fullmatch(r"[0-9a-f]{40,64}", head or ""):
                fk = "\t".join(("ahead", os.path.realpath(str(repo)), base_head, head))
            if fk and fk in _facts(env): ahead = _facts(env)[fk]
            else:
                cnt = env.gq(d, "rev-list", "--count", f"{base}..HEAD")
                ahead = int(cnt.strip()) if cnt and cnt.strip().isdigit() else None
                if fk and ahead is not None: _fact_note(env, fk, ahead)
            if cache is not None: cache[ak] = ahead
    bad, ignored, regen = tidy_changes(d, env) if scan else (False, [], [])
    ref_sha = head if branch and ref else (env.gq(d, "rev-parse", "--verify", "-q", f"refs/heads/{branch}") or "").strip() if branch else ""
    merged = bool(branch and base and branch in _tidy_candidates(repo, base, cache, env) and _tidy_proof(repo, branch, base, None, cache, env))
    info = {"repo": repo, "branch": branch, "dirty": bad, "ignored": ignored, "regen": regen, "busy": busy,
            "base": base, "ahead": ahead, "merged": merged, "head": head, "ref_sha": ref_sha, "scanned": scan}
    if cache is not None: cache[("wt", p)] = info
    return info


def tidy_scan_wt(d, info, env=None):
    """Fill in the expensive dirty/ignored scan once, after cheaper facts have already ruled removal out."""
    if not info.get("scanned"):
        bad, ignored, regen = tidy_changes(d, env)
        info.update(dirty=bad, ignored=ignored, regen=regen, scanned=True)
    return info


AGENT_ARGV0 = {"opencode", "claude", "codex", "grok", "devin", "subq", "hamster", "droid", "gemini", "cursor-agent", "agent", "aider", "goose", "omp"}
IGNORE_ARGV0 = {"du", "ls", "git", "rg", "find"}


def tidy_busy(d, c, env=None):
    """True when a live brief names the worktree or an agent-runner process uses it."""
    d = pathlib.Path(d); p, name = os.path.realpath(d), d.name
    if name.startswith("train-") and env.training(): return True   # its tests may run in a box, with no process here
    if any(x == p or x.startswith(p + os.sep) for x in c.get("cwds", [])): return True
    procs = c.get("procs")
    if procs is None: procs = [str(x).split() for x in c.get("cmds", [])]
    for argv in procs:
        if not argv: continue
        a0 = os.path.basename(argv[0])
        if a0 in IGNORE_ARGV0: continue
        if not (a0 in AGENT_ARGV0 or (a0.startswith("python") and any(os.path.basename(t) in ("run.py", "swarm") for t in argv[1:]))): continue
        for tok in argv[1:]:
            vals = [tok] + ([tok.split("=", 1)[1]] if "=" in tok else [])
            if any(v == p or v.startswith(p + os.sep) for v in vals): return True
    if any(re.fullmatch(rf"(rv-)?{re.escape(name)}(-(cont|retry|rq|s\d+))*", s) for s in c.get("stems", [])): return True
    return any(f"work/{name}" in t or p in t for t in c.get("texts", []))


def tidy_routing(env=None):
    """Routing config as a dict, or {} when absent/bad (tests move the state root and stub the loader)."""
    try: r = env.load_routing()
    except (Exception, SystemExit): return {}
    return r if isinstance(r, dict) else {}


def tidy_repos(R=None, extra=(), env=None):
    """Git toplevels named by routing repos and landing.auto, plus discovered repos."""
    R = tidy_routing(env) if R is None else R
    repos, out, ws = (R.get("repos") if isinstance(R, dict) else None), set(), ""
    def vals(v):
        if isinstance(v, str): yield v
        elif isinstance(v, (list, tuple)):
            for x in v: yield from vals(x)
    if isinstance(repos, dict): ws = os.path.expanduser(str(repos.get("workspace", "") or ""))
    def add(p):
        if not isinstance(p, str) or not p.strip(): return
        p = os.path.expanduser(p.strip())
        if not os.path.isabs(p):
            if not ws: return
            p = os.path.join(ws, p)
        p = os.path.realpath(p)
        if not os.path.isdir(p): return
        fast = _git_fast(p)
        top = fast[0] if fast else env.gq(p, "rev-parse", "--show-toplevel")
        if top and os.path.realpath(str(top).strip()) == p: out.add(p)
    if isinstance(repos, dict):
        for k, v in repos.items():
            if k not in ("workspace", "shared_dirs"):
                for x in vals(v): add(x)
        if ws: add(ws)
        if not out and ws and os.path.isdir(ws) and not os.path.islink(ws):
            for d in sorted(pathlib.Path(ws).iterdir()):
                if d.is_dir() and not d.is_symlink(): add(str(d))
    elif isinstance(repos, (list, tuple)):
        for x in vals(repos): add(x)
    if isinstance(R, dict):
        landing = R.get("landing")
        for x in vals(landing.get("auto", [str(env.root)]) if isinstance(landing, dict) else [str(env.root)]): add(x)
        if isinstance(landing, dict):
            for x in vals(landing.get("pr_only", [])): add(x)
    for x in extra:
        if x: add(str(x))
    return sorted(out)


def tidy_reconcile(c, repos, dry, env=None, cache=None):
    """Landing proof is truth: add proven lane branches to landed, drop stale READY, reconcile telemetry."""
    proven, st = {}, _tidy_statuses(cache, env)
    try: raw = json.loads(env.read(env.root / PROVEN) or "{}")   # proven by an earlier sweep: holds while the tip has not moved and the base head is unchanged
    except ValueError: raw = {}
    if not isinstance(raw, dict): raw = {}
    before, base_heads = {}, {}
    if isinstance(raw, dict):
        before = raw.get("proven") if isinstance(raw.get("proven"), dict) else raw
        if isinstance(raw.get("base"), dict): base_heads = raw["base"]
    if not isinstance(before, dict): before = {}
    try: stamp = json.loads(env.read(env.root / PROVEN_BASE) or "{}")
    except ValueError: stamp = {}
    if isinstance(stamp, dict) and stamp: base_heads = stamp   # the per-pass stamp outranks the outcome file's copy
    if not isinstance(base_heads, dict): base_heads = {}
    for repo in repos:
        base = tidy_base(repo, env, cache)
        if base:
            proven[repo] = {}
            bhk = ("basehead", repo, base)
            if cache is not None and bhk in cache: base_head = cache[bhk]
            else:
                base_head = (env.gq(repo, "rev-parse", base) or "").strip()
                if cache is not None: cache[bhk] = base_head
            hold = base_head and base_heads.get(repo) == base_head   # a moved base head re-proves every cached positive
            for b, tip in _tidy_candidates(repo, base, cache, env).items():
                memo = cache.get(("proof", repo, base, b)) if cache is not None else None
                blessed = before.get(repo, {}).get(b) == tip if isinstance(before.get(repo), dict) else False
                if hold and blessed:
                    ok, how = True, ""
                elif memo is not None:
                    ok, how = memo, cache.get(("proofhow", repo, base, b), "")
                else:
                    ok, how = _landed_proof(repo, b, base, st, env, cache)
                if cache is not None: cache[("proof", repo, base, b)] = ok
                if cache is not None: cache[("proofhow", repo, base, b)] = how
                if ok: proven[repo][b] = tip
                elif not dry: env.log_no_landed(env.root, b, how)
    heads = {}
    for repo in repos:
        base = tidy_base(repo, env, cache)
        if base:
            bhk = ("basehead", repo, base)
            heads[repo] = cache[bhk] if cache is not None and bhk in cache else (env.gq(repo, "rev-parse", base) or "").strip()
    if not dry:
        env.put(PROVEN, json.dumps({"proven": proven, "base": heads}))
        env.put(PROVEN_BASE, json.dumps(heads))
    all_proven = set().union(*proven.values()) if proven else set()
    added = []
    if not dry:
        p = env.landed_file(env.root)
        with env.landed_lock(env.root):
            cur = env.read(p); have = set(cur.split())
            add = sorted(b for b in all_proven if b.startswith("lane/") and b not in have)
            if add:
                with open(p, "a") as f:
                    if cur and not cur.endswith("\n"): f.write("\n")
                    f.write("".join(b + "\n" for b in add))
        added = add
        c["landed"] = all_proven | env.archived_landed(env.root)   # archived lanes left refs/heads, still landed
        f = env.land_ready_file(env.root)
        if f.exists():
            lines = env.read(f).splitlines(keepends=True)
            keep = [l for l in lines if not (len(l.split("\t")) > 1 and l.split("\t")[1] in all_proven)]
            if len(keep) != len(lines): env.put(f.name, "".join(keep))
        if env.telemetry_file(env.root).exists():
            try: env.credit_lands(all_proven)
            except sqlite3.Error: pass
    else: c["landed"] = all_proven | env.archived_landed(env.root)
    return added, all_proven


def tidy_leftover_dir(d, env=None):
    """Plain leftover scratch/merge dirs under work/ (never a registered worktree or repo checkout)."""
    d = pathlib.Path(d)
    if d.is_symlink() or not d.is_dir() or os.path.exists(os.path.join(d, ".git")): return False
    if d.parent == env.root / "work":
        if d.name == "land": return not any(d.iterdir())
        return d.name.startswith(("merge", "scratch", "landing", "land", "tmp-", "train-"))
    return d.parent == env.root / "work" / "land"


def tidy_committed(bid, rec, c, statuses, env=None, cache=None):
    """True only with proof the producer's work is committed/landed."""
    branch, w, repo = f"lane/{bid}-swarm", env.root / "work" / bid, ""
    if w.is_dir():
        info = tidy_wt(w, cache=cache, env=env)
        if info:
            repo = info["repo"]
            if info["dirty"]: return False
            if info["merged"] or (info["ahead"] and info["ahead"] > 0): return True
    if not repo and rec.get("cwd"):
        top = env.gq(rec["cwd"], "rev-parse", "--show-toplevel")
        if top: repo = os.path.realpath(top.strip())
    if repo and (base := tidy_base(repo, env, cache)) and _tidy_proof(repo, branch, base, statuses, cache=cache, env=env): return True
    row = statuses.get(bid)
    if row and len(row) > 3 and row[3] == "ok":
        for x in row[4:]:
            if (m := re.search(r"commits=(\d+)", x)) and int(m.group(1)) > 0: return True
    return False


def _tidy_pressure(conf, env=None):
    """(free_pct, work_gb, guard) from the tidy disk thresholds."""
    try:
        u = shutil.disk_usage(str(env.root / "work" if (env.root / "work").exists() else env.root))
        free_pct = 100.0 * u.free / u.total if u.total else 100.0
    except OSError: free_pct = 100.0
    work_gb = env.du(env.root / "work") / GIB if (env.root / "work").is_dir() else 0.0
    return free_pct, work_gb, bool(history.disk_hold(env.root, conf)) or work_gb > float(conf["work_max_gb"])


def _systemd_unit_paths():
    """Paths named by user systemd units (with drop-ins), %h expanded, read once per pass."""
    home = os.path.expanduser("~")
    base = os.path.join(home, ".config", "systemd", "user")
    paths = []
    def add(raw):
        raw = raw.strip()
        while raw and raw[0] in "-@+!:":
            raw = raw[1:]
        if not raw: return
        raw = raw.replace("%h", home)
        if raw.startswith("~/"): raw = home + raw[1:]
        if not raw.startswith("/"): return
        p = os.path.normpath(raw)
        paths.append(p)
        rp = os.path.realpath(p)
        if rp != p: paths.append(rp)
    seen_dirs = set()
    stack = [base]
    while stack:
        d = stack.pop()
        rd = os.path.realpath(d)
        if rd in seen_dirs: continue
        seen_dirs.add(rd)
        try: entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError: continue
        for e in entries:
            if e.is_dir(follow_symlinks=True):
                stack.append(e.path)
            elif e.is_file(follow_symlinks=False) or (e.is_symlink() and not e.is_dir()):
                try:
                    text = pathlib.Path(e.path).read_text(errors="replace")
                except OSError:
                    continue
                lines = text.splitlines()
                joined, hold = [], ""
                for line in lines:
                    if hold:
                        line = hold + line; hold = ""
                    if line.endswith("\\") and not line.endswith("\\\\"):
                        hold = line[:-1]; continue
                    joined.append(line)
                if hold: joined.append(hold)
                for line in joined:
                    s = line.strip()
                    if not s or s.startswith(("#", ";")) or "=" not in s: continue
                    key, _, val = s.partition("=")
                    key, val = key.strip(), val.strip()
                    if not val: continue
                    if key == "WorkingDirectory":
                        try: toks = shlex.split(val)
                        except ValueError: toks = val.split()
                        add(toks[0].strip("\"'") if toks else "")
                    elif key == "EnvironmentFile":
                        try: toks = shlex.split(val)
                        except ValueError: toks = val.split()
                        for t in toks: add(t)
                    elif key in ("ExecStart", "ExecStartPre"):
                        try: toks = shlex.split(val)
                        except ValueError: toks = val.split()
                        for t in toks: add(t)
    return tuple(paths)


def _unit_protects(paths, p):
    """True when a unit names a path at or under p."""
    rp = os.path.realpath(str(p))
    np = os.path.normpath(str(p))
    for u in paths:
        for base in {np, rp}:
            b = base.rstrip("/") or "/"
            if u == b or u.startswith(b + "/" if b != "/" else "/"):
                return True
    return False


class _TidyRun:
    """Accumulators and shared removal actions for one tidy sweep."""

    def __init__(self, env, dry):
        self.env, self.dry = env, dry
        self.rows, self.kept, self.kept_bytes = [], {}, {}
        self.removed, self.freed, self.wt_removed = 0, 0, 0
        self.repos, self.deferred = set(), []
        self.unit_paths = _systemd_unit_paths()

    def protected(self, p):
        return _unit_protects(self.unit_paths, p)

    def keep(self, reason, p="", size=None):
        """Record a kept path and its reason."""
        self.kept[reason] = self.kept.get(reason, 0) + 1
        if size is not None: self.kept_bytes[reason] = self.kept_bytes.get(reason, 0) + (size or 0)
        self.rows.append((str(p), reason, size or 0))

    def gone(self, p, reason, size=0, repo=""):
        """Record a removed path, adding its size to the freed total."""
        size = size or 0
        self.removed += 1; self.freed += size; self.rows.append((str(p), reason, size))

    def remove_wt(self, d, repo, why, size, pin_sha=None, force=(), reflog_sha=None):
        """Pin and remove one worktree, or record why it was kept."""
        env = self.env
        d = pathlib.Path(d)
        if self.protected(d): self.keep("systemd unit", d, size); return False
        if size is None: size = env.du(d)
        if self.dry: self.wt_removed += 1; self.gone(d, why, size); return True
        tips = None
        if reflog_sha:
            only = env.gq(d, "log", "-g", "--format=%H", "HEAD")
            if only is not None and only.split() and set(only.split()) == {reflog_sha}: tips = []   # a branch still at every reflog head leaves nothing unpinned
        if tips is None: tips = env.reflog_tips(repo, d)
        if tips is None: self.keep("reflog check failed", d, size); return False
        if tips and not env.pin(repo, d.name, tips): self.keep("reflog pin failed", d, size); return False
        sha = pin_sha or (env.gq(d, "rev-parse", "HEAD") or "").strip()
        if sha and not env.pin_tidy(repo, d.name, sha): self.keep("swarm-pin failed", d, size); return False
        rc, _ = env.niced("git", "-C", repo, "worktree", "remove", *force, str(d))
        if rc:
            gitdir = (env.gq(d, "rev-parse", "--absolute-git-dir") or "").strip()
            if os.path.exists(os.path.join(str(d), ".gitmodules")) or (gitdir and os.path.isdir(os.path.join(gitdir, "modules"))):
                rc, _ = env.niced("git", "-C", repo, "worktree", "remove", "--force", str(d))
                if rc == 0: why += "+submodule force"
        if rc: self.keep("worktree remove failed", d, size); return False
        self.wt_removed += 1; self.gone(d, why, size, repo); self.repos.add(repo); return True


class _TidyContext:
    """Read-only inputs shared by the tidy sweep phases."""

    def __init__(self, *, env, dry, now, conf, c, statuses, fail_ids, cache, job_age, out_cut, old_cut, work_gb, work_over, guard, free_pct):
        self.env, self.dry, self.now, self.conf = env, dry, now, conf
        self.c, self.statuses, self.cache, self.fail_ids = c, statuses, cache, fail_ids
        self.job_age, self.out_cut, self.old_cut = job_age, out_cut, old_cut
        self.work_gb, self.work_over = work_gb, work_over
        self.guard, self.free_pct = guard, free_pct


def _tidy_worktrees_under(work):
    """Every child worktree dir under work/, plus the children of work/land/."""
    wts = []
    if work.is_dir() and not work.is_symlink():
        for d in sorted(work.iterdir()):
            if d.is_symlink() or not d.is_dir(): continue
            kids = [x for x in sorted(d.iterdir()) if x.is_dir() and not x.is_symlink()] if d.name == "land" else []
            if kids: wts += kids; continue
            wts.append(d)
    return wts


def _tidy_discover_repos(wts, cache, env):
    """Repos owning the discovered worktrees, cached by common git dir."""
    discovered = set()
    for d in wts:
        fast = _git_fast(d)
        common = fast[2] if fast else env.gq(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
        cache[("common", os.path.realpath(d))] = common
        if common and str(common).strip():
            repo = os.path.dirname(str(common).strip())
            if os.path.isdir(repo): discovered.add(os.path.realpath(repo))
    return discovered


def _wt_ct(cache, d, env, head=""):
    """Newest commit time of a worktree, memoized per path and HEAD for one pass."""
    p = os.path.realpath(str(d))
    k = ("ct", p, head)
    if cache is not None and k in cache: return cache[k]
    fk = "ct\t" + head if re.fullmatch(r"[0-9a-f]{40,64}", head or "") else ""
    if fk and fk in _facts(env): ct = _facts(env)[fk]
    else:
        ct = int(env.gq(d, "log", "-1", "--format=%ct") or 0)
        if fk and ct: _fact_note(env, fk, ct)
    if cache is not None: cache[k] = ct
    return ct


def _touched_after(d, cutoff, env):
    """True when any file under d (REGEN dirs pruned) has mtime over cutoff. Stops at the first hit, so a tree
    touched recently costs one shallow scan instead of env.newest's walk of every file; the answer to
    'max(ct, newest) over cutoff' is unchanged, only the spent walk is cut."""
    regen = getattr(env, "REGEN", REGEN)
    for r, ds, fs in os.walk(d):
        ds[:] = [x for x in ds if x not in regen]
        for f in fs:
            try:
                if os.lstat(os.path.join(r, f)).st_mtime > cutoff: return True
            except OSError: pass
    return False


def _tidy_busy_pass(ctx, d):
    """tidy_busy against the sweep's own snapshot, answered once per path per pass: ctx.c is frozen for the
    pass, so the 2-3 checks per worktree (fast path, post-scan, deferred/other sweeps) are one answer.
    The dirty-tree path still re-reads live processes itself (its snapshot may be minutes old)."""
    k = ("busy", os.path.realpath(str(d)))
    if k in ctx.cache: return ctx.cache[k]
    got = tidy_busy(d, ctx.c, ctx.env)
    ctx.cache[k] = got
    return got


def _tidy_dirty_worktree(run, ctx, d, info):
    """Keep a dirty tree younger than a day; otherwise archive small ignored paths, pin and force-remove it."""
    env, now = ctx.env, ctx.now
    ct = _wt_ct(ctx.cache, d, env, info["head"])
    if now - ct < 86400 or _touched_after(d, now - 86400, env):
        run.keep("dirty <24h", d, None); return
    sha = None
    if not ctx.dry:
        if tidy_busy(d, env.gather_live(), env): run.keep("in use", d, None); return   # the sweep's own snapshot may be minutes old
        if any((env.du(d / e) if (d / e).is_dir() else (d / e).lstat().st_size) > ARCHIVE_MAX for e in info["ignored"]):
            run.keep("dirty, ignored files over 50 MB", d, None); return
        if info["ignored"] and not env.archive_ignored(d.name, d, info["ignored"]):
            run.keep("archive failed", d, None); return
        sha = env.pin_dirty(info["repo"], d.name, d)
        if not sha: run.keep("dirty, not pinned", d, None); return
    run.remove_wt(d, info["repo"], "dirty >24h (pinned)", None, None if ctx.dry else sha, ("--force",))


def _tidy_worktree_why(run, ctx, d, info, name, branch, tip_match, train, size):
    """Removal reason for a clean worktree, or None after recording why it stays."""
    env, now = ctx.env, ctx.now
    if branch:
        if train:
            if info["merged"] or info["ahead"] == 0: why = "train merged" if info["merged"] else "train ended"
            elif tip_match and _tidy_proof(info["repo"], branch, info["base"], cache=ctx.cache, env=env): why = "train landed (branch ref kept)"
            elif tip_match and tidy_picked(d, info["base"], env, fact_key=_picked_fact_key(info, ctx.cache)): why = "train patches on base (branch ref kept)"
            else: run.keep("unmerged train", d, size); return None
        elif info["merged"]: why = "merged"
        elif info["ahead"] == 0: why = "failed/no-change old"
        elif not tip_match: run.keep("unmerged (branch ref moved)", d, size); return None
        else: why = "finished clean (branch ref kept)"
    else: why = "detached finished (pinned)"
    if info["ignored"]: why += "+ignored-only"
    # A finished lane already on base needs no two-hour grace period.
    row = ctx.statuses.get(name)
    finished = (row and row[3] in {"ok", "reviewed", "dropped"} and not train
                and branch == f"lane/{name}-swarm" and tip_match and info["ahead"] == 0)
    if not finished:
        ct = _wt_ct(ctx.cache, d, env, info["head"])
        if ctx.work_over:
            last = max(ct, env.newest(d))   # deferred removal sorts by this value, so it is still measured in full
            if now - last < ctx.job_age:
                run.deferred.append((last, d, info["repo"], size, why, info["head"], info["ignored"])); return None
        elif now - ct < ctx.job_age or _touched_after(d, now - ctx.job_age, env):
            run.keep("recent <2h", d, size); return None
    if info["ignored"] and not ctx.dry and not env.archive_ignored(name, d, info["ignored"]):
        run.keep("archive failed", d, size); return None
    return why


def _tidy_sweep_worktrees(run, ctx, wts):
    """Handle each registered worktree under work/: leftovers, dirty trees and finished lanes; return seen paths."""
    env = ctx.env
    seen_paths = set()
    for d in wts:
        seen_paths.add(os.path.realpath(d))
        if run.protected(d): run.keep("systemd unit", d, None); continue
        fast = _git_fast(d)
        if fast and _tidy_busy_pass(ctx, d):
            busy = any(os.path.exists(os.path.join(fast[1], f)) for f in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"))
            run.keep("merge/rebase in progress" if busy else "in use", d, None)
            continue
        info = tidy_wt(d, ctx.cache, env, scan=False)
        if not info:
            if tidy_leftover_dir(d, env) and not _tidy_busy_pass(ctx, d):
                size = env.du(d)
                if ctx.dry: run.gone(d, "leftover merge dir", size)
                elif env.rmtree(d) == 0: run.gone(d, "leftover merge dir", size)
                else: run.keep("leftover remove failed", d, size)
            else: run.keep("not a worktree", d)
            continue
        size = None
        if info["busy"]: run.keep("merge/rebase in progress", d, size); continue
        if _tidy_busy_pass(ctx, d): run.keep("in use", d, size); continue
        name, branch = d.name, info["branch"]
        tip_match = bool(branch) and bool(info["ref_sha"]) and info["head"] == info["ref_sha"]
        train = bool(branch) and (name.startswith(("train-", "land-", "merge", "landing")) or d.parent.name == "land" or branch.startswith(("land/", "train/")))
        row = ctx.statuses.get(name)
        finished = (row and row[3] in {"ok", "reviewed", "dropped"} and not train
                    and branch == f"lane/{name}-swarm" and tip_match and info["ahead"] == 0)
        if not ctx.dry and not ctx.work_over and not finished:
            ct = _wt_ct(ctx.cache, d, env, info["head"])
            if ctx.now - ct < ctx.job_age:
                run.keep("recent <2h", d, size)   # clean or dirty, a tree this new stays; the status scan cannot change that
                continue
        tidy_scan_wt(d, info, env)
        if info["dirty"]:
            _tidy_dirty_worktree(run, ctx, d, info); continue
        why = _tidy_worktree_why(run, ctx, d, info, name, branch, tip_match, train, size)
        if why is None: continue
        run.remove_wt(d, info["repo"], why, size, info["head"], reflog_sha=info["ref_sha"] if tip_match else None)
    return seen_paths


def _tidy_sweep_deferred(run, ctx):
    """When work/ is over its cap, remove deferred recent trees oldest first until under the cap."""
    if not run.deferred or not ctx.work_over: return
    env = ctx.env
    cap = float(ctx.conf["work_max_gb"]) * GIB
    for last, d, repo, size, why, sha, ignored in sorted(run.deferred, key=lambda x: x[0]):
        if ctx.work_gb * GIB - run.freed <= cap: run.keep("recent <2h", d, size); continue
        if _tidy_busy_pass(ctx, d): run.keep("in use", d, size); continue
        if ignored and not ctx.dry and not env.archive_ignored(d.name, d, ignored): run.keep("archive failed", d, size); continue
        run.remove_wt(d, repo, why, size, sha)


def _tidy_sweep_other_worktrees(run, ctx, sweep_repos, seen_paths):
    """Other registered worktrees in swept repos: a proven-merged branch, one under /tmp idle for a day, or an old dirty branch/detached one outside /tmp (pinned and force-removed); its commits are pinned."""
    env, now = ctx.env, ctx.now
    for repo in sweep_repos:
        out = env.niced("git", "--no-optional-locks", "-C", repo, "worktree", "list", "--porcelain")
        porcelain = out[1] if out[0] == 0 else ""
        for i, block in enumerate((b for b in porcelain.split("\n\n") if b.strip())):
            if i == 0: continue   # main checkout: never touch
            wtp = next((l[9:].strip() for l in block.splitlines() if l.startswith("worktree ")), "")
            ref = next((l[7:].strip() for l in block.splitlines() if l.startswith("branch ")), "")
            rp = os.path.realpath(wtp) if wtp else ""
            tmp = _inside(rp, TMP) if rp else False
            if not rp: continue
            if rp in seen_paths or rp == os.path.realpath(repo) or not os.path.isdir(rp) or os.path.islink(wtp): continue
            seen_paths.add(rp)
            if run.protected(rp): run.keep("systemd unit", rp, None); continue
            info = tidy_wt(rp, ctx.cache, env)
            if not info or info["busy"]: continue
            if info["dirty"]:
                if not tmp: _tidy_dirty_worktree(run, ctx, pathlib.Path(rp), info)
                continue
            if not info["merged"] and not (tmp and now - _wt_ct(ctx.cache, rp, env, info["head"]) > 86400 and not _touched_after(rp, now - 86400, env)): continue
            size = env.du(rp)
            if _tidy_busy_pass(ctx, pathlib.Path(rp)): run.keep("in use", rp, size); continue
            if info["ignored"] and not ctx.dry and not env.archive_ignored(pathlib.Path(rp).name, rp, info["ignored"]):
                run.keep("archive failed", rp, size); continue
            why = ("merged" if info["merged"] else "idle in /tmp (pinned)") + ("+ignored-only" if info["ignored"] else "")
            run.remove_wt(pathlib.Path(rp), info["repo"] or repo, why, size, info["head"])


def _tidy_prune_repos(run, ctx):
    """Prune the swept repos' worktree metadata and drop work/land once empty."""
    if ctx.dry: return
    for repo in run.repos: ctx.env.niced("git", "-C", repo, "worktree", "prune")
    land_dir = ctx.env.root / "work" / "land"
    if land_dir.is_dir() and not land_dir.is_symlink() and not any(land_dir.iterdir()):
        try: land_dir.rmdir()
        except OSError: pass


def _tidy_known_paths(briefs, run, conf, env):
    """Tidy roots plus every real repo/brief cwd, used to guard declared scratch paths and tmp entries."""
    roots = tidy_roots(conf, env)
    known = set()
    for cwd in {rec["cwd"] for rec in briefs.values() if rec.get("cwd") and os.path.isdir(rec["cwd"])}:   # most name a job folder long gone
        fast = _git_fast(cwd)
        top = fast[0] if fast else env.gq(cwd, "rev-parse", "--show-toplevel")
        if top: known.add(os.path.realpath(str(top).strip()))
    known |= {os.path.realpath(r) for r in run.repos}
    return roots, known


def _tidy_scratch_index(briefs):
    """Map declared paths to (brief id, kind) pairs and scratch producers to their brief ids."""
    by_path, scratch_prod = {}, {}
    for bid, rec in briefs.items():
        for kind, raw in rec["decls"]:
            key = os.path.abspath(os.path.expanduser(raw.strip()))
            by_path.setdefault(key, set()).add((bid, kind))
            if kind == "scratch": scratch_prod.setdefault(key, set()).add(bid)
    return by_path, scratch_prod


def _tidy_sweep_scratch(run, ctx, briefs, roots, known):
    """Delete declared scratch paths once their consumer is ok or their producer is committed/merged."""
    env = ctx.env
    by_path, scratch_prod = _tidy_scratch_index(briefs)
    for key, decls in sorted(by_path.items()):
        ap, err = tidy_safe(key, roots, known, env)
        if err: run.keep("refused: " + err, key); continue
        if not os.path.lexists(ap): continue
        p = pathlib.Path(key)
        consumers = {bid for bid, kind in decls if kind == "consumes"}
        prods = {bid for bid, kind in decls if kind == "scratch"} | scratch_prod.get(key, set())
        prods |= set(p.parts) & briefs.keys()
        name = p.name
        for i, ch in enumerate(name):
            if ch in ".-" and name[:i] in briefs: prods.add(name[:i])
        size = env.du(ap) if os.path.isdir(ap) and not os.path.islink(ap) else os.lstat(ap).st_size
        trigger = ""
        if any((row := ctx.statuses.get(bid)) and row[3] == "ok" for bid in consumers): trigger = "consumer ok"
        if not trigger:
            for bid in prods:
                if tidy_committed(bid, briefs.get(bid, {}), ctx.c, ctx.statuses, env, cache=ctx.cache): trigger = "producer merged/report committed"; break
        if not trigger:
            run.keep("scratch waiting", ap, size)
            continue
        if ctx.dry: run.gone(ap, "scratch: " + trigger, size); continue
        try:
            if os.path.islink(ap): os.unlink(ap)
            elif os.path.isdir(ap):
                if env.rmtree(ap): raise OSError("rmtree failed")
            else: os.unlink(ap)
            run.gone(ap, "scratch: " + trigger, size)
        except OSError: run.keep("scratch remove failed", ap, size)


def _tidy_pack_out(run, ctx, out, out_cut, old_cut):
    """Pack old out logs and .files dirs per day into archives, keeping recent, unlanded and failure logs."""
    env, dry = ctx.env, ctx.dry
    landed_ids = {w[5:-6] if w.startswith("lane/") and w.endswith("-swarm") else w for w in ctx.c["landed"]}
    entries = []
    try:
        with os.scandir(out) as it:
            for e in it:
                try:
                    if e.name.endswith((".log", ".session.json")) and e.is_file() and not e.is_symlink():
                        st = e.stat()
                        entries.append((e.name, pathlib.Path(e.path), st.st_mtime, e.name.split(".", 1)[0], st.st_size, e.name.endswith(".log")))
                    elif e.name.endswith(".files") and e.is_dir() and not e.is_symlink():
                        st = e.stat()
                        entries.append((e.name, pathlib.Path(e.path), st.st_mtime, e.name[:-6].split(".", 1)[0], 0 if st.st_mtime >= ctx.out_cut else st.st_size, False))
                except OSError:
                    continue
    except OSError:
        pass
    fail_logs = sorted((x for x in entries if x[5] and x[3] in ctx.fail_ids), key=lambda x: x[2], reverse=True)
    keep_fail = {x[0] for x in fail_logs[:200]}
    by_day = {}
    for name, p, mt, jid, size, _ in sorted(entries):
        if p.name.endswith(".files"):
            if mt < out_cut: mt, size = max(env.newest(p), mt), env.du(p)   # a recent folder stays whatever its size: not measured
        if name in keep_fail: run.keep("failure log (last 200)", p, size); continue
        if mt >= out_cut: run.keep("out recent", p, size); continue
        if jid not in landed_ids and jid not in ctx.c["landed"] and mt >= old_cut: run.keep("unlanded <30d", p, size); continue
        if dry: run.gone(p, "out archive", size); continue
        day = dt.datetime.fromtimestamp(mt, dt.timezone.utc).strftime("%Y-%m-%d")
        by_day.setdefault(day, []).append((p, size))
    for day, items in sorted(by_day.items()):
        if _pack_out_archive(out, day, [p for p, _ in items]):
            for p, size in items:
                try:
                    if p.is_dir():
                        if env.rmtree(p): raise OSError("rmtree failed")
                    else: p.unlink()
                    run.gone(p, "out archived", size)
                except OSError: run.keep("out remove failed", p, size)
        else:
            for p, size in items: run.keep("out archive failed", p, size)


def _tidy_expire_archives(run, ctx, out):
    """Remove out/archive tar.zst packs older than archive_days."""
    env, now = ctx.env, ctx.now
    adir = out / "archive"
    if not (adir.is_dir() and not adir.is_symlink()): return
    arc_cut = now - float(ctx.conf["archive_days"]) * 86400
    for p in sorted(adir.iterdir()):
        if not p.name.endswith(".tar.zst") or p.is_symlink() or not p.is_file(): continue
        size = p.stat().st_size
        cut_day = dt.datetime.fromtimestamp(arc_cut, dt.timezone.utc).strftime("%Y-%m-%d")
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.tar\.zst", p.name)
        if p.stat().st_mtime >= arc_cut and not (m and m[1] < cut_day): run.keep("archive recent", p, size); continue
        if ctx.dry: run.gone(p, "archive expired", size); continue
        try: p.unlink(); run.gone(p, "archive expired", size)
        except OSError: run.keep("archive remove failed", p, size)


def _tidy_sweep_out(run, ctx):
    """Archive old out/ entries and expire old out/archive packs."""
    env = ctx.env
    out = env.root / "out"
    if out.is_dir() and not out.is_symlink():
        _tidy_pack_out(run, ctx, out, ctx.out_cut, ctx.old_cut)
        _tidy_expire_archives(run, ctx, out)


def _tidy_archive_dirs(run, ctx):
    """Move old archive-dir files into done/ and drop queue-merged files older than 3 days."""
    env, dry, now = ctx.env, ctx.dry, ctx.now
    for name in (*ARCHIVE_DIRS, *ctx.conf["archive_dirs"], "queue-merged"):
        d = env.root / name
        if not d.is_dir() or d.is_symlink(): continue
        cutoff = now - (3 if name == "queue-merged" else 7) * 86400
        for p in sorted(d.iterdir()):
            try:
                if p.is_symlink() or not p.is_file() or p.stat().st_mtime >= cutoff: continue
                size = p.stat().st_size
                if name == "queue-merged":
                    if not dry: p.unlink()
                    run.rows.append((str(p), "merged >3d", size))
                elif (env.root / "done" / p.name).exists(): run.keep("archive collision", p, size)
                else:
                    if not dry:
                        dest = env.root / "done" / p.name; p.rename(dest); os.utime(dest, None)
                        history.append(env.status_file(env.root), env.status_stamp(), p.stem, "-", "archived", name)
                    run.rows.append((str(p), f"archived {name}", size))
            except OSError: run.keep("archive failed", p)
        if not dry and not any(d.iterdir()):
            try: d.rmdir()
            except OSError: pass


def _tidy_clean_leftovers(run, ctx):
    """Remove old files and symlinks under done/ and taken/, archiving old briefs first."""
    env, dry, old_cut = ctx.env, ctx.dry, ctx.old_cut
    for base in [env.root / "done", env.root / "taken"]:
        if not base.is_dir() or base.is_symlink(): continue
        for r, ds, fs in os.walk(base, followlinks=False):
            links = [n for n in ds if pathlib.Path(r, n).is_symlink()]
            ds[:] = [n for n in ds if n not in links]
            for n in links + fs:
                p = pathlib.Path(r, n)
                try:
                    stt = p.lstat()
                    if stt.st_mtime >= old_cut: continue
                    size = 0 if p.is_symlink() else stt.st_size
                    brief = (not p.is_symlink()) and stat.S_ISREG(stt.st_mode) and n.endswith(".md") and not dry
                    if brief and _brief_archive(p, env.root, stt.st_mtime) is None:
                        run.keep("brief archive failed", p, size); continue
                    if dry: run.gone(p, "old leftover", size)
                    else: p.unlink(); run.gone(p, "old leftover", size)
                except OSError: run.keep("leftover remove failed", p)


def _tmp_sweep(run, ctx, opens, live, base, names, cut, reason, every=False):
    """Remove old owned/listed tmp entries under base that are not busy, live or held open."""
    env, dry, conf = ctx.env, ctx.dry, ctx.conf
    rb = os.path.realpath(base)
    busy = {o[len(rb)+1:].split(os.sep, 1)[0] for o in opens if o.startswith(rb + os.sep)}
    inside = [rb] if rb in live else [o for o in live if o != rb]
    for name in sorted(names):
        p = os.path.join(base, name)
        kind = "listed" if every else _tmp_kind(name, p, conf["tmp_globs"])
        if not kind: continue
        try: stt = os.lstat(p)
        except OSError: continue
        if stat.S_ISLNK(stt.st_mode): run.keep("tmp symlink refused", p); continue
        if stt.st_uid != os.getuid(): continue
        try:
            guard, label, size = tmp_scan.inspect_entry(p, stt, kind, cut)
        except OSError: run.keep("tmp unreadable", p); continue
        if guard: run.keep(guard, p); continue
        why = label or reason
        if name in busy: run.keep("tmp open", p); continue
        if (any(p in t for t in ctx.c.get("texts", []))
                or any(o == p or o.startswith(p + os.sep) for o in live)
                or any(p.startswith(o + os.sep) for o in inside)):
            run.keep("tmp live brief", p); continue
        if stat.S_ISDIR(stt.st_mode): size = env.du(p)
        if dry: run.gone(p, why, size); continue
        try:
            if label == "tmp empty": os.rmdir(p)
            elif stat.S_ISDIR(stt.st_mode):
                if env.rmtree(p): raise OSError("rmtree failed")
            else: os.unlink(p)
        except OSError: run.keep("tmp remove failed", p, size); continue
        run.gone(p, why, size); env.log_line("tidy", f"{why}: {p}")


def _tidy_sweep_tmp(run, ctx, known):
    """Sweep /tmp and tidy.tmp_dirs for old swarm-owned or listed entries."""
    if not (os.path.isdir(TMP) and not os.path.islink(TMP)): return
    opens = tmp_scan.open_paths()
    live = {os.path.realpath(x) for x in ctx.c.get("cwds", [])} | known
    try: names = os.listdir(TMP)
    except OSError: names = []
    _tmp_sweep(run, ctx, opens, live, TMP, names, ctx.now - 86400, "tmp swarm leftover")
    for d in (os.path.join(TMP, x) for x in ctx.conf["tmp_dirs"]):
        if os.path.isdir(d) and not os.path.islink(d):
            _tmp_sweep(run, ctx, opens, live, d, os.listdir(d), ctx.now - 3 * 86400, f"{os.path.basename(d)} tmp old", every=True)
    idle.sweep(run, ctx, opens, live, TMP)


def _tidy_finish(run, ctx, sweep_repos, archived, st):
    """Write the dry TSV, format and store the summary line, save disk history and notify on guard."""
    env, dry, conf = ctx.env, ctx.dry, ctx.conf
    if dry:
        try:
            (env.root / "out").mkdir(exist_ok=True)
            (env.root / "out" / "tidy-dry.tsv").write_text(
                "path\treason\tbytes\n" + "".join(f"{p}\t{r}\t{b}\n" for p, r, b in run.rows))
        except OSError: pass
    kept_s = ", ".join(f"{k} {v}" + (f" ({run.kept_bytes[k] / GIB:.2f} GB)" if k in run.kept_bytes else "")
                       for k, v in sorted(run.kept.items())) or "none"
    if dry:
        line = (f"dry: would remove {run.wt_removed} worktrees, {run.freed / GIB:.2f} GB freed, {len(sweep_repos)} repos swept; "
                f"kept {sum(run.kept.values())} ({kept_s}); guard {'on' if ctx.guard else 'off'}")
    else:
        after_gb = env.du(env.root / "work") / GIB if (env.root / "work").is_dir() else 0.0
        line = (f"{run.wt_removed} worktrees removed, {run.freed / GIB:.2f} GB freed, {len(sweep_repos)} repos swept; "
                f"kept {sum(run.kept.values())} ({kept_s}); guard {'on' if ctx.guard else 'off'}; free {ctx.free_pct:.0f}%, work {ctx.work_gb:.2f} GB before, {after_gb:.2f} GB after")
        history.save_work_disk(env.root, {"tidy": conf})
    if archived: line += f"; {archived}"
    if not dry and (second := idle.box(conf["box_env"])): line += f"; {second}"
    st["tidy"] = line
    if ctx.guard and not dry:
        env.post(st, _config.status_recipient(), f"swarm tidy disk guard: free {ctx.free_pct:.0f}% (min {conf['min_free_pct']}% or {conf['min_free_gb']} GB), work {ctx.work_gb:.1f} GB (max {conf['work_max_gb']}); age limits halved; {line}")
    return line


def _tidy_run(st, dry=None, conf=None, now=None, env=None):
    """One tidy sweep: reconcile landed proof, remove finished clean worktrees, archive small ignored paths and declared scratch; dry changes nothing."""
    now = time.time() if now is None else now
    if dry is None: dry = bool(env.DRY) if env is not None else False
    held_pressure = conf.get("_pressure") if isinstance(conf, dict) else None
    conf = dict(tidy_conf(conf, env))
    with _step_log(env, "prelude"):
        c, (statuses, fail_ids), briefs = env.gather_live(), tidy_statuses(env), tidy_briefs(env)
        free_pct, work_gb, guard = held_pressure if held_pressure is not None else _tidy_pressure(conf, env)
        half = 2 if guard else 1
        job_age, out_cut, old_cut = 2 * 3600 / half, now - float(conf["out_days"]) * 86400 / half, now - 30 * 86400 / half
        work_over = work_gb > float(conf["work_max_gb"])
        cache = {"statuses": statuses}
        run = _TidyRun(env, dry)
        ctx = _TidyContext(env=env, dry=dry, now=now, conf=conf, c=c, statuses=statuses, fail_ids=fail_ids, cache=cache,
                           job_age=job_age, out_cut=out_cut, old_cut=old_cut, work_gb=work_gb,
                           work_over=work_over, guard=guard, free_pct=free_pct)
        wts = _tidy_worktrees_under(env.root / "work")
        discovered = _tidy_discover_repos(wts, cache, env)
        sweep_repos = env.tidy_repos(env.tidy_routing(), discovered)
    from swarm.core.landing.proof import ref_pass
    with ref_pass():   # refs stay stable until the archive hook moves them below
        with _step_log(env, "reconcile"):
            tidy_reconcile(c, sweep_repos, dry, env, cache)
        with _step_log(env, "sweep_worktrees"):
            seen_paths = _tidy_sweep_worktrees(run, ctx, wts)
        with _step_log(env, "deferred"):
            _tidy_sweep_deferred(run, ctx)
        with _step_log(env, "other_worktrees"):
            _tidy_sweep_other_worktrees(run, ctx, sweep_repos, seen_paths)
        with _step_log(env, "prune_repos"):
            _tidy_prune_repos(run, ctx)
    archived = ""
    if not dry:
        with _step_log(env, "archive_hook"):
            archived = env.archive_hook(env.root)
    with ref_pass():
        with _step_log(env, "known_paths"):
            roots, known = _tidy_known_paths(briefs, run, conf, env)
        with _step_log(env, "scratch"):
            _tidy_sweep_scratch(run, ctx, briefs, roots, known)
    with _step_log(env, "out"):
        _tidy_sweep_out(run, ctx)
    with _step_log(env, "archive_dirs"):
        _tidy_archive_dirs(run, ctx)
    with _step_log(env, "leftovers"):
        _tidy_clean_leftovers(run, ctx)
    with _step_log(env, "tmp"):
        _tidy_sweep_tmp(run, ctx, known)
    with _step_log(env, "finish"):
        _proof_neg_flush(env)
        _facts_flush(env)
        line = _tidy_finish(run, ctx, sweep_repos, archived, st)
    return line


def tidy(st, dry=None, conf=None, now=None, env=None):
    """Hourly sweep: 5m load under tidy.load_max, one lock; dry is unthrottled."""
    now = time.time() if now is None else now
    if dry is None: dry = bool(env.DRY) if env is not None else False
    conf = tidy_conf(conf, env)
    lock_f = None
    if not dry:
        with _step_log(env, "gate"):
            swept = st.get("swept")
            if swept is not None and now - float(swept) < TIDY_PRESSURE_MIN: return "not due"
            pr = _tidy_pressure(conf, env)   # one disk read for the gate checks below, not one per check
            if swept is not None and now - float(swept) < SWEEP_EVERY and not pr[2]: return "not due"
            try: load5 = float(os.getloadavg()[1])
            except (OSError, AttributeError): load5 = 0.0
            load_max = float(conf.get("load_max") or 0.7 * (os.cpu_count() or 1))
            if load5 >= load_max and not pr[2]:
                return f"skipped: 5m load {load5:.1f} >= {load_max:g}, retry next tick"
            lock_f = open(env.root / ".tidy.lock", "a+")
            try: fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lock_f.close(); return "skipped: tidy sweep already running"
    run_conf = dict(conf)
    if not dry: run_conf["_pressure"] = pr
    try: line = env._tidy_run(st, dry=dry, conf=run_conf, now=now)
    finally:
        if lock_f:
            try: fcntl.flock(lock_f, fcntl.LOCK_UN)
            except OSError: pass
            lock_f.close()
    if not dry:
        st["swept"] = now; env.log_line("tidy", line); st["_tidy_logged"] = True
    return line


def tidy_repo_of(path, env=None):
    """Owning repo root for a checkout/worktree path, else None."""
    p = os.path.realpath(os.path.expanduser(str(path)))
    if not os.path.exists(p): return None
    fast = _git_fast(p)
    common = fast[2] if fast else env.gq(p, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and str(common).strip():
        c = os.path.realpath(str(common).strip())
        return os.path.dirname(c) if os.path.basename(c) == ".git" else c
    top = fast[0] if fast else env.gq(p, "rev-parse", "--show-toplevel")
    return os.path.realpath(str(top).strip()) if top and str(top).strip() else None


def _queued_briefs(r0, env):
    """(stems, texts) of the queued briefs: a queued review names its worktree as cwd before it starts."""
    qs = sorted((r0 / "queue").glob("*.md")) if (r0 / "queue").is_dir() else []
    return [p.stem for p in qs], [env.read(p) for p in qs]


def tidy_reap(repo, branches, root=None, dry=False, env=None):
    """Remove clean idle worktrees for branches; branch kept, reflog tips pinned."""
    if isinstance(branches, str): branches = [branches]
    branches = {str(b).strip() for b in branches if b and str(b).strip()}
    repo = tidy_repo_of(repo, env)
    if not repo or not branches: return []
    c0, r0 = env.gather(root, read_briefs=False), pathlib.Path(root) if root is not None else env.root
    taken = list((r0 / "taken").glob("*.md")) if (r0 / "taken").is_dir() else []
    c = {**c0, "stems": [p.stem for p in taken], "texts": [env.read(p) for p in taken]}
    queued = None
    porcelain, removed = env.gq(repo, "worktree", "list", "--porcelain") or "", []
    unit_paths = _systemd_unit_paths()
    for block in (b for b in porcelain.split("\n\n") if b.strip()):
        lines = block.splitlines()
        wtp = next((l[9:].strip() for l in lines if l.startswith("worktree ")), ""); ref = next((l[7:].strip() for l in lines if l.startswith("branch ")), "")
        if not wtp or not ref.startswith("refs/heads/"): continue
        br = ref.removeprefix("refs/heads/")
        if br not in branches: continue
        rp = os.path.realpath(wtp)
        if rp == os.path.realpath(repo) or not os.path.isdir(rp) or os.path.islink(wtp) or rp in {os.path.realpath(x) for x in c["cwds"]}: continue
        if _unit_protects(unit_paths, rp): continue
        info = tidy_wt(pathlib.Path(rp), env=env)
        if not info or info["branch"] != br or info["dirty"] or info["busy"] or tidy_busy(pathlib.Path(rp), c, env): continue
        if queued is None: queued = _queued_briefs(r0, env)   # read only once a worktree is about to go
        if tidy_busy(pathlib.Path(rp), {**c, "stems": c["stems"] + queued[0], "texts": c["texts"] + queued[1]}, env): continue
        size = env.du(rp)
        if dry: removed.append((rp, size)); continue
        tips = env.reflog_tips(info["repo"] or repo, pathlib.Path(rp))
        if tips is None or (tips and not env.pin(info["repo"] or repo, pathlib.Path(rp).name, tips)): continue
        if env.niced("git", "-C", info["repo"] or repo, "worktree", "remove", str(rp))[0]: continue
        removed.append((rp, size))
    if removed and not dry: env.niced("git", "-C", repo, "worktree", "prune")
    left = env.gq(repo, "worktree", "list", "--porcelain") or ""
    gone = {p for p, _ in removed}
    for block in left.split("\n\n"):
        lines = block.splitlines()
        wtp = next((l[9:].strip() for l in lines if l.startswith("worktree ")), "")
        if os.path.realpath(wtp) not in gone: branches -= {l[18:].strip() for l in lines if l.startswith("branch refs/heads/")}
    return removed + _reap_scratch(env, r0, repo, branches, dry)


def _reap_scratch(env, root, repo, branches, dry):
    """Remove the scratch: paths the landed or dropped jobs behind these branches declared."""
    out, ids = [], [b[5:-6] for b in branches if b.startswith("lane/") and b.endswith("-swarm")]
    roots = tidy_roots(tidy_conf(None, env), env) if ids else []
    pending = [env.read(p) for d in ("queue", "taken") for p in (root / d).glob("*.md")] if ids else []
    for bid in ids:
        for f in [root / "done" / f"{bid}.md"]:
            if not f.is_file() or (root / "taken" / f.name).exists() or (root / "queue" / f.name).exists(): continue
            for raw in re.findall(r"^scratch:[ \t]*(.+?)[ \t]*$", env.read(f), re.M):
                ap, err = tidy_safe(os.path.expanduser(raw), roots, {os.path.realpath(repo)}, env)
                if err or not os.path.lexists(ap) or any(ap in t or raw in t for t in pending): continue
                real_dir = os.path.isdir(ap) and not os.path.islink(ap)
                size = env.du(ap) if real_dir else os.lstat(ap).st_size
                if not dry:
                    if real_dir:
                        if env.rmtree(ap): continue
                    else: os.unlink(ap)
                    env.log_line("tidy", f"scratch at landing ({bid}): {ap}")
                out.append((ap, size))
    return out
