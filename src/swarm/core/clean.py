"""Worktree, scratch, stale-log and leftover cleanup for the ops loop."""
from __future__ import annotations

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
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import time

from swarm.core import config as _config
from swarm.core import history, tmp_scan

MARK = {".venv": ("pyvenv.cfg",), "target": ("CACHEDIR.TAG", ".rustc_info.json")}
REGEN = {"node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"} | set(MARK)
GIB = 1024 ** 3
ARCHIVE_MAX = 50 * 1024 * 1024
# ---- 8a tidy: worktrees, declared scratch paths, old out logs and leftovers; disk guard halves age limits
SWEEP_EVERY, SWEEP_LOAD, TIDY_PRESSURE_MIN = 3600, 8.0, 20 * 60
TMP = os.path.realpath("/tmp")
_HEX16, _HEX8 = "[0-9a-f]" * 16, "[0-9a-f]" * 8
SWARM_TMP_GLOBS = (
    "fx-job-*", "fx-one-*", "fx-two-*", "work-*.res", "work-*.err", "uv-*.lock",   # test fixtures; uv tool lock, skipped while held open
    "job-*", f"*-{_HEX16}.*", f"*-{_HEX16}-*-{_HEX8}.*", "bg[0-9]*", "swarm-*", "boxrefs-*", "snap-*-*",   # box job workspace/files, box background dirs and swarm temp dirs
    "sw-check-base-*", "campaign-plan-*", "testguard-*", ".spawn-*", "tmp*", "cancel-*",   # tests/conftest.py isolate(), tests/test_cancel.py
    "feed-*", "refresh-fail-*",   # walletradar tests: merchant feed, refresh scripts
    "com.google.Chrome.*", ".com.google.Chrome.*",   # headless Chrome profiles and Chrome temp files (signed/exact prefix)
    "private-price-cache-*.lock", "private-book-*.lock",   # private-repo price/book locks
    "crss-no-live-model.*", "wr-redirects-*", "ct-*",   # test shims, walletradar redirects, private-repo-3 token check
    "sync-*", "refresh-json-*", "apply-activity-*", "feed-race-*",   # walletradar scratch repos
)
# Writer signatures for the standard 24-hour sweep
_STATUS = history.status_file("").name
TMP_SIGNED = {"tmp*": (_config.ROUTING_NAME, _STATUS), "cancel-*": (_STATUS,), "feed-*": ("pricing.json",), "refresh-fail-*": ("scripts",)}
# extra writer signatures: glob -> tuples of files that must all exist inside the dir
TMP_SIGS = {"crss-no-live-model.*": (("claude", "codex", "agy"),), "wr-redirects-*": (("frontend/scripts/build-redirects.js",),),
            "ct-*": (("a.css",), ("a.html",), ("a.js",)), "sync-*": (("T.md",), ("scripts", "data", "frontend")),
            "refresh-json-*": (("bin", "data", "scripts"),), "apply-activity-*": (("data", "frontend", "scripts"),),
            "feed-*": (("feed.xml",),),
            "tmp*": (("c.csv", "d.json", "monthly.csv", "o.csv"), ("bin", "m.log", "w"), ("ARMS.csv", "QUEUE.md", "STATUS.json", "out.md"), ("boxes.json",),
                     ("A37_BOXES.tsv", "boxes.json", "boxes.json.lock"), (".a37_peak", "AGENT37_WATCH.log"), ("LANE_BENCH.tsv", "LANE_BENCH.md", "lane_bench.json"))}
TMP_EMPTY_PREFIXES = ("com.google.Chrome.chrome_",)   # Chrome's own unpacker dirs: empty and this exact prefix
TMP_CHROME_FILE = re.compile(r"^\.com\.google\.Chrome\.[A-Za-z0-9]{6}$")
TMP_NO_GIT = ("crss-no-live-model.*", "wr-redirects-*", "ct-*", "sync-*", "refresh-json-*", "apply-activity-*", "feed-race-*")


def _tmp_sig_ok(name, p, mode):
    """True when the entry carries its writer's signature (or is an allowed empty/fixed-prefix leftover)."""
    if name.startswith(TMP_EMPTY_PREFIXES):
        try: return stat.S_ISDIR(mode) and not os.listdir(p)
        except OSError: return False
    if name.startswith("com.google.Chrome."):
        return stat.S_ISDIR(mode) and os.path.lexists(os.path.join(p, "SingletonCookie"))
    if name.startswith(".com.google.Chrome."): return bool(TMP_CHROME_FILE.match(name)) and stat.S_ISREG(mode)
    if stat.S_ISDIR(mode) and any(fnmatch.fnmatchcase(name, g) for g in TMP_NO_GIT) and os.path.lexists(os.path.join(p, ".git")):
        return False
    sig = next((s for g, s in TMP_SIGNED.items() if fnmatch.fnmatchcase(name, g)), None)
    sigs = next((v for g, v in TMP_SIGS.items() if fnmatch.fnmatchcase(name, g)), ())
    if not sig and not sigs: return True
    isdir = stat.S_ISDIR(mode)
    return isdir and ((bool(sig) and any(os.path.exists(os.path.join(p, x)) for x in sig))
                      or (bool(sigs) and any(all(os.path.exists(os.path.join(p, x)) for x in req) for req in sigs)))
OPENCODE_NEVER = ("claude-",)
PROVEN = "tidy_proven.json"   # {repo: {branch: tip}} with landing proof
ARCHIVE_DIRS = ("queue-parked", "queue-paused-1215", "queue-paused-hamster-1219", "parked-owner-1217", "haiku1216", "queue-rejected")   # queue-duet is live (gather_live)


def tidy_conf(conf=None, env=None):
    base = {"out_days": 14, "archive_days": 190, "min_free_pct": 15, "work_max_gb": 150, "roots": [], "load_max": SWEEP_LOAD}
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
    return dict(x.split(" ", 1) for x in (env.gq(repo, "for-each-ref", f"--merged={base}", "--format=%(refname:lstrip=2) %(objectname)", "refs/heads") or "").splitlines())


def _landed_proof(repo, branch, base=None, statuses=None, env=None):
    """(ok, how) from the injected landed proof only: never the landed ledger or branch --merged alone."""
    base = base or tidy_base(repo, env)
    if not base: return False, "no base"
    return env.landed_proof(repo, branch, base, status_file=env.status_file(env.root))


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
    ok, _ = _landed_proof(repo, branch, base, statuses if statuses is not None else _tidy_statuses(cache, env), env)
    if cache is not None: cache[key] = ok
    return ok


def tidy_picked(d, base, env=None):
    """True when every commit ahead of base is patch-equivalent on it; a merge commit has no patch id, so it never is."""
    if not base or (env.gq(d, "rev-list", "--merges", "--count", f"{base}..HEAD") or "").strip() != "0": return False
    lines = [x for x in (env.gq(d, "cherry", base, "HEAD") or "").splitlines() if x]
    return bool(lines) and all(x.startswith("- ") for x in lines)


def tidy_changes(d, env=None):
    """(bad, ignored, regen): tracked changes, ignored non-regenerable paths, regenerable dirs."""
    st = env.gq(d, "status", "--porcelain", "-z", "--ignored=matching")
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


def tidy_wt(d, cache=None, env=None):
    p = os.path.realpath(d)
    ck = ("common", p)
    if cache is not None and ck in cache: common = cache[ck]
    else:
        common = env.gq(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if cache is not None: cache[ck] = common
    top = env.gq(d, "rev-parse", "--show-toplevel")
    if not top or not common or os.path.realpath(top.strip()) != p: return None
    repo, branch = os.path.dirname(common.strip()), (env.gq(d, "symbolic-ref", "-q", "--short", "HEAD") or "").strip()
    gitdir = (env.gq(d, "rev-parse", "--absolute-git-dir") or "").strip()
    busy = bool(gitdir) and any(os.path.exists(os.path.join(gitdir, f)) for f in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"))
    base, ahead = tidy_base(repo, env, cache), None
    if base:
        cnt = env.gq(d, "rev-list", "--count", f"{base}..HEAD")
        ahead = int(cnt.strip()) if cnt and cnt.strip().isdigit() else None
    bad, ignored, regen = tidy_changes(d, env)
    head = (env.gq(d, "rev-parse", "HEAD") or "").strip()
    ref_sha = (env.gq(d, "rev-parse", "--verify", "-q", f"refs/heads/{branch}") or "").strip() if branch else ""
    merged = bool(branch and base and branch in _tidy_candidates(repo, base, cache, env) and _tidy_proof(repo, branch, base, None, cache, env))
    return {"repo": repo, "branch": branch, "dirty": bad, "ignored": ignored, "regen": regen, "busy": busy,
            "base": base, "ahead": ahead, "merged": merged, "head": head, "ref_sha": ref_sha}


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
        top = env.gq(p, "rev-parse", "--show-toplevel")
        if top and os.path.realpath(top.strip()) == p: out.add(p)
    if isinstance(repos, dict):
        for k, v in repos.items():
            if k not in ("workspace", "shared_dirs", "parallel_max"):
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
    try: before = json.loads(env.read(env.root / PROVEN) or "{}")   # proven by an earlier sweep: holds while the tip has not moved and is still in base
    except ValueError: before = {}
    if not isinstance(before, dict): before = {}
    for repo in repos:
        base = tidy_base(repo, env, cache)
        if base:
            proven[repo] = {}
            for b, tip in _tidy_candidates(repo, base, cache, env).items():
                ok, how = (True, "") if before.get(repo, {}).get(b) == tip else _landed_proof(repo, b, base, st, env)
                if cache is not None: cache[("proof", repo, base, b)] = ok
                if ok: proven[repo][b] = tip
                elif not dry: env.log_no_landed(env.root, b, how)
    if not dry: env.put(PROVEN, json.dumps(proven))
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


def tidy_committed(bid, rec, c, statuses, env=None):
    """True only with proof the producer's work is committed/landed."""
    branch, w, repo = f"lane/{bid}-swarm", env.root / "work" / bid, ""
    if w.is_dir():
        info = tidy_wt(w, env=env)
        if info:
            repo = info["repo"]
            if info["dirty"]: return False
            if info["merged"] or (info["ahead"] and info["ahead"] > 0): return True
    if not repo and rec.get("cwd"):
        top = env.gq(rec["cwd"], "rev-parse", "--show-toplevel")
        if top: repo = os.path.realpath(top.strip())
    if repo and (base := tidy_base(repo, env)) and _tidy_proof(repo, branch, base, statuses, env=env): return True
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
    return free_pct, work_gb, (free_pct < float(conf["min_free_pct"]) or work_gb > float(conf["work_max_gb"]))


def _tidy_run(st, dry=None, conf=None, now=None, env=None):
    """One tidy sweep: reconcile landed proof, remove finished clean worktrees, archive small ignored paths and declared scratch; dry changes nothing."""
    now = time.time() if now is None else now
    if dry is None: dry = bool(env.DRY) if env is not None else False
    conf = tidy_conf(conf, env)
    c, (statuses, fail_ids), briefs = env.gather_live(), tidy_statuses(env), tidy_briefs(env)
    free_pct, work_gb, guard = _tidy_pressure(conf, env)
    half = 2 if guard else 1
    job_age, out_cut, old_cut = 2 * 3600 / half, now - float(conf["out_days"]) * 86400 / half, now - 30 * 86400 / half
    rows, kept, kept_bytes, removed, wt_removed, freed, repos = [], {}, {}, 0, 0, 0, set()
    deferred, work_over = [], work_gb > float(conf["work_max_gb"])
    cache = {"statuses": statuses}

    def keep(reason, p="", size=None):
        kept[reason] = kept.get(reason, 0) + 1
        if size is not None: kept_bytes[reason] = kept_bytes.get(reason, 0) + (size or 0)
        rows.append((str(p), reason, size or 0))

    def gone(p, reason, size=0, repo=""):
        nonlocal removed, freed
        size = size or 0
        removed += 1; freed += size; rows.append((str(p), reason, size))

    def remove_wt(d, repo, why, size, pin_sha=None, force=()):
        nonlocal removed, freed, wt_removed
        d = pathlib.Path(d)
        if size is None: size = env.du(d)
        if dry: wt_removed += 1; gone(d, why, size); return True
        tips = env.reflog_tips(repo, d)
        if tips is None: keep("reflog check failed", d, size); return False
        if tips and not env.pin(repo, d.name, tips): keep("reflog pin failed", d, size); return False
        sha = pin_sha or (env.gq(d, "rev-parse", "HEAD") or "").strip()
        if sha and not env.pin_tidy(repo, d.name, sha): keep("swarm-pin failed", d, size); return False
        rc, _ = env.niced("git", "-C", repo, "worktree", "remove", *force, str(d))
        if rc:
            gitdir = (env.gq(d, "rev-parse", "--absolute-git-dir") or "").strip()
            if os.path.exists(os.path.join(str(d), ".gitmodules")) or (gitdir and os.path.isdir(os.path.join(gitdir, "modules"))):
                rc, _ = env.niced("git", "-C", repo, "worktree", "remove", "--force", str(d))
                if rc == 0: why += "+submodule force"
        if rc: keep("worktree remove failed", d, size); return False
        wt_removed += 1; gone(d, why, size, repo); repos.add(repo); return True

    work, wts = env.root / "work", []
    if work.is_dir() and not work.is_symlink():
        for d in sorted(work.iterdir()):
            if d.is_symlink() or not d.is_dir(): continue
            kids = [x for x in sorted(d.iterdir()) if x.is_dir() and not x.is_symlink()] if d.name == "land" else []
            if kids: wts += kids; continue
            wts.append(d)
    discovered = set()
    for d in wts:
        common = env.gq(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
        cache[("common", os.path.realpath(d))] = common
        if common and common.strip():
            repo = os.path.dirname(common.strip())
            if os.path.isdir(repo): discovered.add(os.path.realpath(repo))
    sweep_repos = env.tidy_repos(env.tidy_routing(), discovered)
    added_landed, merged_git = tidy_reconcile(c, sweep_repos, dry, env, cache)
    seen_paths = set()
    for d in wts:
        seen_paths.add(os.path.realpath(d))
        info = tidy_wt(d, cache, env)
        if not info:
            if tidy_leftover_dir(d, env) and not tidy_busy(d, c, env):
                size = env.du(d)
                if dry: gone(d, "leftover merge dir", size)
                elif env.rmtree(d) == 0: gone(d, "leftover merge dir", size)
                else: keep("leftover remove failed", d, size)
            else: keep("not a worktree", d)
            continue
        size = None
        if info["busy"]: keep("merge/rebase in progress", d, size); continue
        if tidy_busy(d, c, env): keep("in use", d, size); continue
        if info["dirty"]:
            ct = int(env.gq(d, "log", "-1", "--format=%ct") or 0)
            if now - ct < 86400 or now - max(ct, env.newest(d)) < 86400: keep("dirty <24h", d, size); continue
            if not dry:
                if tidy_busy(d, env.gather_live(), env): keep("in use", d, size); continue   # the sweep's own snapshot may be minutes old
                if any((env.du(d / e) if (d / e).is_dir() else (d / e).lstat().st_size) > ARCHIVE_MAX for e in info["ignored"]): keep("dirty, ignored files over 50 MB", d, size); continue
                if info["ignored"] and not env.archive_ignored(d.name, d, info["ignored"]): keep("archive failed", d, size); continue
                sha = env.pin_dirty(info["repo"], d.name, d)
                if not sha: keep("dirty, not pinned", d, size); continue
            remove_wt(d, info["repo"], "dirty >24h (pinned)", size, None if dry else sha, ("--force",)); continue
        name, branch = d.name, info["branch"]
        tip_match = bool(branch) and bool(info["ref_sha"]) and info["head"] == info["ref_sha"]
        train = bool(branch) and (name.startswith(("train-", "land-", "merge", "landing")) or d.parent.name == "land" or branch.startswith(("land/", "train/")))
        if branch:
            if train:
                if info["merged"] or info["ahead"] == 0: why = "train merged" if info["merged"] else "train ended"
                elif tip_match and _tidy_proof(info["repo"], branch, info["base"], cache=cache, env=env): why = "train landed (branch ref kept)"
                elif tip_match and tidy_picked(d, info["base"], env): why = "train patches on base (branch ref kept)"
                else: keep("unmerged train", d, size); continue
            elif info["merged"]: why = "merged"
            elif info["ahead"] == 0: why = "failed/no-change old"
            elif not tip_match: keep("unmerged (branch ref moved)", d, size); continue
            else: why = "finished clean (branch ref kept)"
        else: why = "detached finished (pinned)"
        if info["ignored"]: why += "+ignored-only"
        # A finished lane already on base needs no two-hour grace period.
        row = statuses.get(name)
        finished = (row and row[3] in {"ok", "reviewed", "dropped"} and not train
                    and branch == f"lane/{name}-swarm" and tip_match and info["ahead"] == 0)
        if not finished:
            ct = int(env.gq(d, "log", "-1", "--format=%ct") or 0)
            last = ct if (not work_over and now - ct < job_age) else max(ct, env.newest(d))
            if now - last < job_age:
                if work_over: deferred.append((last, d, info["repo"], size, why, info["head"], info["ignored"])); continue
                keep("recent <2h", d, size); continue
        if info["ignored"] and not dry and not env.archive_ignored(name, d, info["ignored"]):
            keep("archive failed", d, size); continue
        remove_wt(d, info["repo"], why, size, info["head"])
    if deferred and work_over:
        cap = float(conf["work_max_gb"]) * GIB
        for last, d, repo, size, why, sha, ignored in sorted(deferred, key=lambda x: x[0]):
            if work_gb * GIB - freed <= cap: keep("recent <2h", d, size); continue
            if tidy_busy(d, c, env): keep("in use", d, size); continue
            if ignored and not dry and not env.archive_ignored(d.name, d, ignored): keep("archive failed", d, size); continue
            remove_wt(d, repo, why, size, sha)

    # any other registered worktree in the swept repos: a proven-merged branch, or one under /tmp (reviewers' checkouts) idle for a day; its commits are pinned
    for repo in sweep_repos:
        out = env.niced("git", "--no-optional-locks", "-C", repo, "worktree", "list", "--porcelain")
        porcelain = out[1] if out[0] == 0 else ""
        for i, block in enumerate((b for b in porcelain.split("\n\n") if b.strip())):
            if i == 0: continue   # main checkout: never touch
            wtp = next((l[9:].strip() for l in block.splitlines() if l.startswith("worktree ")), ""); ref = next((l[7:].strip() for l in block.splitlines() if l.startswith("branch ")), "")
            rp = os.path.realpath(wtp) if wtp else ""; tmp = _inside(rp, TMP) if rp else False
            if not rp or not (tmp or ref.startswith("refs/heads/")): continue
            if rp in seen_paths or rp == os.path.realpath(repo) or not os.path.isdir(rp) or os.path.islink(wtp): continue
            seen_paths.add(rp)
            info = tidy_wt(rp, cache, env)
            if not info or info["dirty"] or info["busy"]: continue
            if not info["merged"] and not (tmp and now - max(int(env.gq(rp, "log", "-1", "--format=%ct") or 0), env.newest(rp)) > 86400): continue
            size = env.du(rp)
            if tidy_busy(pathlib.Path(rp), c, env): keep("in use", rp, size); continue
            if info["ignored"] and not dry and not env.archive_ignored(pathlib.Path(rp).name, rp, info["ignored"]):
                keep("archive failed", rp, size); continue
            remove_wt(pathlib.Path(rp), info["repo"] or repo, ("merged" if info["merged"] else "idle in /tmp (pinned)") + ("+ignored-only" if info["ignored"] else ""), size, info["head"])
    if not dry:
        for repo in repos: env.niced("git", "-C", repo, "worktree", "prune")
        land_dir = env.root / "work" / "land"
        if land_dir.is_dir() and not land_dir.is_symlink() and not any(land_dir.iterdir()):
            try: land_dir.rmdir()
            except OSError: pass
    archived = ""
    if not dry: archived = env.archive_hook(env.root)
    roots = tidy_roots(conf, env)
    known = set()
    for cwd in {rec["cwd"] for rec in briefs.values() if rec.get("cwd") and os.path.isdir(rec["cwd"])}:   # most name a job folder long gone
        top = env.gq(cwd, "rev-parse", "--show-toplevel")
        if top: known.add(os.path.realpath(top.strip()))
    known |= {os.path.realpath(r) for r in repos}
    by_path, scratch_prod = {}, {}
    for bid, rec in briefs.items():
        for kind, raw in rec["decls"]:
            key = os.path.abspath(os.path.expanduser(raw.strip()))
            by_path.setdefault(key, set()).add((bid, kind))
            if kind == "scratch": scratch_prod.setdefault(key, set()).add(bid)
    for key, decls in sorted(by_path.items()):
        ap, err = tidy_safe(key, roots, known, env)
        if err: keep("refused: " + err, key); continue
        consumers = {bid for bid, kind in decls if kind == "consumes"}
        prods = {bid for bid, kind in decls if kind == "scratch"} | scratch_prod.get(key, set())
        for bid in briefs:
            if bid in pathlib.Path(key).parts or pathlib.Path(key).name.startswith((bid + ".", bid + "-")): prods.add(bid)
        trigger = ""
        if any((row := statuses.get(bid)) and row[3] == "ok" for bid in consumers): trigger = "consumer ok"
        if not trigger:
            for bid in prods:
                if tidy_committed(bid, briefs.get(bid, {}), c, statuses, env): trigger = "producer merged/report committed"; break
        exists = os.path.lexists(ap)
        size = (env.du(ap) if os.path.isdir(ap) and not os.path.islink(ap) else (os.lstat(ap).st_size if exists else 0))
        if not trigger:
            if exists: keep("scratch waiting", ap, size)
            continue
        if not exists: continue
        if dry: gone(ap, "scratch: " + trigger, size); continue
        try:
            if os.path.islink(ap): os.unlink(ap)
            elif os.path.isdir(ap):
                if env.rmtree(ap): raise OSError("rmtree failed")
            else: os.unlink(ap)
            gone(ap, "scratch: " + trigger, size)
        except OSError: keep("scratch remove failed", ap, size)

    out, fail_logs = env.root / "out", []
    landed_ids = {w[5:-6] if w.startswith("lane/") and w.endswith("-swarm") else w for w in c["landed"]}
    if out.is_dir() and not out.is_symlink():
        for p in out.glob("*.log"):
            if p.is_file() and not p.is_symlink() and p.name.split(".", 1)[0] in fail_ids: fail_logs.append(p)
        fail_logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        keep_fail = set(fail_logs[:200])
        by_day = {}
        for p in sorted(out.iterdir()):
            if p.name.endswith((".log", ".session.json")) and p.is_file() and not p.is_symlink():
                mt, jid, size = p.stat().st_mtime, p.name.split(".", 1)[0], p.stat().st_size
            elif p.name.endswith(".files") and p.is_dir() and not p.is_symlink():
                mt, jid, size = p.stat().st_mtime, p.name[:-6].split(".", 1)[0], 0
                if mt < out_cut: mt, size = max(env.newest(p), mt), env.du(p)   # a recent folder stays whatever its size: not measured
            else: continue
            if p in keep_fail: keep("failure log (last 200)", p, size); continue
            if mt >= out_cut: keep("out recent", p, size); continue
            if jid not in landed_ids and jid not in c["landed"] and mt >= old_cut: keep("unlanded <30d", p, size); continue
            if dry: gone(p, "out archive", size); continue
            day = dt.datetime.fromtimestamp(mt, dt.timezone.utc).strftime("%Y-%m-%d")
            by_day.setdefault(day, []).append((p, size))
        for day, items in sorted(by_day.items()):
            if _pack_out_archive(out, day, [p for p, _ in items]):
                for p, size in items:
                    try:
                        if p.is_dir():
                            if env.rmtree(p): raise OSError("rmtree failed")
                        else: p.unlink()
                        gone(p, "out archived", size)
                    except OSError: keep("out remove failed", p, size)
            else:
                for p, size in items: keep("out archive failed", p, size)
        adir = out / "archive"
        if adir.is_dir() and not adir.is_symlink():
            arc_cut = now - float(conf["archive_days"]) * 86400
            for p in sorted(adir.iterdir()):
                if not p.name.endswith(".tar.zst") or p.is_symlink() or not p.is_file(): continue
                size = p.stat().st_size
                cut_day = dt.datetime.fromtimestamp(arc_cut, dt.timezone.utc).strftime("%Y-%m-%d")
                m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.tar\.zst", p.name)
                if p.stat().st_mtime >= arc_cut and not (m and m[1] < cut_day): keep("archive recent", p, size); continue
                if dry: gone(p, "archive expired", size); continue
                try: p.unlink(); gone(p, "archive expired", size)
                except OSError: keep("archive remove failed", p, size)

    for name in (*ARCHIVE_DIRS, "queue-merged"):
        d = env.root / name
        if not d.is_dir() or d.is_symlink(): continue
        cutoff = now - (3 if name == "queue-merged" else 7) * 86400
        for p in sorted(d.iterdir()):
            try:
                if p.is_symlink() or not p.is_file() or p.stat().st_mtime >= cutoff: continue
                size = p.stat().st_size
                if name == "queue-merged":
                    if not dry: p.unlink()
                    rows.append((str(p), "merged >3d", size))
                elif (env.root / "done" / p.name).exists(): keep("archive collision", p, size)
                else:
                    if not dry:
                        dest = env.root / "done" / p.name; p.rename(dest); os.utime(dest, None)
                        with open(env.status_file(env.root), "a") as fh: fh.write(f"{env.status_stamp()}\t-\t{p.stem}\tarchived\t{name}\n")
                    rows.append((str(p), f"archived {name}", size))
            except OSError: keep("archive failed", p)
        if not dry and not any(d.iterdir()):
            try: d.rmdir()
            except OSError: pass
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
                        keep("brief archive failed", p, size); continue
                    if dry: gone(p, "old leftover", size)
                    else: p.unlink(); gone(p, "old leftover", size)
                except OSError: keep("leftover remove failed", p)

    if os.path.isdir(TMP) and not os.path.islink(TMP):
        opens = tmp_scan.open_paths()
        live = {os.path.realpath(x) for x in c.get("cwds", [])} | known
        def tmp_sweep(base, names, cut, reason, patterns=None):
            rb = os.path.realpath(base)
            busy = {o[len(rb)+1:].split(os.sep, 1)[0] for o in opens if o.startswith(rb + os.sep)}
            inside = [rb] if rb in live else [o for o in live if o != rb]
            for name in sorted(names):
                if name in (".", "..") or name.startswith(OPENCODE_NEVER): continue
                if patterns is not None and not any(fnmatch.fnmatchcase(name, g) for g in patterns): continue
                p = os.path.join(base, name)
                try: stt = os.lstat(p)
                except OSError: continue
                if stat.S_ISLNK(stt.st_mode): keep("tmp symlink refused", p); continue
                if stt.st_uid != os.getuid(): continue
                try:
                    guard, label, size = tmp_scan.inspect_entry(p, stt, _tmp_sig_ok(name, p, stt.st_mode), cut)
                except OSError: keep("tmp unreadable", p); continue
                if guard: keep(guard, p); continue
                why = label or reason
                if name in busy: keep("tmp open", p); continue
                if (any(p in t for t in c.get("texts", []))
                        or any(o == p or o.startswith(p + os.sep) for o in live)
                        or any(p.startswith(o + os.sep) for o in inside)):
                    keep("tmp live brief", p); continue
                if stat.S_ISDIR(stt.st_mode): size = env.du(p)
                if dry: gone(p, why, size); continue
                try:
                    if label == "tmp empty": os.rmdir(p)
                    elif stat.S_ISDIR(stt.st_mode):
                        if env.rmtree(p): raise OSError("rmtree failed")
                    else: os.unlink(p)
                except OSError: keep("tmp remove failed", p, size); continue
                gone(p, why, size)
        try: names = os.listdir(TMP)
        except OSError: names = []
        tmp_sweep(TMP, names, now - 86400, "tmp swarm leftover", SWARM_TMP_GLOBS)
        oc = os.path.join(TMP, "opencode")
        if os.path.isdir(oc) and not os.path.islink(oc):
            try: oc_names = os.listdir(oc)
            except OSError: oc_names = []
            tmp_sweep(oc, oc_names, now - 3 * 86400, "opencode tmp old")

    if dry:
        try:
            (env.root / "out").mkdir(exist_ok=True); (env.root / "out" / "tidy-dry.tsv").write_text("path\treason\tbytes\n" + "".join(f"{p}\t{r}\t{b}\n" for p, r, b in rows))
        except OSError: pass
    kept_s = ", ".join(f"{k} {v}" + (f" ({kept_bytes[k] / GIB:.2f} GB)" if k in kept_bytes else "") for k, v in sorted(kept.items())) or "none"
    if dry:
        line = (f"dry: would remove {wt_removed} worktrees, {freed / GIB:.2f} GB freed, {len(sweep_repos)} repos swept; "
                f"kept {sum(kept.values())} ({kept_s}); guard {'on' if guard else 'off'}")
    else:
        after_gb = env.du(env.root / "work") / GIB if (env.root / "work").is_dir() else 0.0
        line = (f"{wt_removed} worktrees removed, {freed / GIB:.2f} GB freed, {len(sweep_repos)} repos swept; "
                f"kept {sum(kept.values())} ({kept_s}); guard {'on' if guard else 'off'}; free {free_pct:.0f}%, work {work_gb:.2f} GB before, {after_gb:.2f} GB after")
        history.save_work_disk(env.root, {"tidy": conf})
    if archived: line += f"; {archived}"
    st["tidy"] = line
    if guard and not dry: env.post(st, _config.status_recipient(), f"swarm tidy disk guard: free {free_pct:.0f}% (min {conf['min_free_pct']}%), work {work_gb:.1f} GB (max {conf['work_max_gb']}); age limits halved; {line}")
    return line


def tidy(st, dry=None, conf=None, now=None, env=None):
    """Hourly sweep: 5m load < 8, one lock; dry is unthrottled."""
    now = time.time() if now is None else now
    if dry is None: dry = bool(env.DRY) if env is not None else False
    conf = tidy_conf(conf, env)
    lock_f = None
    if not dry:
        if st.get("swept") is not None and now - float(st["swept"]) < SWEEP_EVERY:
            if now - float(st["swept"]) < TIDY_PRESSURE_MIN or not _tidy_pressure(conf, env)[2]: return "not due"
        try: load5 = float(os.getloadavg()[1])
        except (OSError, AttributeError): load5 = 0.0
        if load5 >= float(conf.get("load_max", SWEEP_LOAD)) and not _tidy_pressure(conf, env)[2]:
            return f"skipped: 5m load {load5:.1f} >= {float(conf.get('load_max', SWEEP_LOAD)):g}, retry next tick"
        lock_f = open(env.root / ".tidy.lock", "a+")
        try: fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_f.close(); return "skipped: tidy sweep already running"
    try: line = env._tidy_run(st, dry=dry, conf=conf, now=now)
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
    common = env.gq(p, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and common.strip():
        c = os.path.realpath(common.strip())
        return os.path.dirname(c) if os.path.basename(c) == ".git" else c
    top = env.gq(p, "rev-parse", "--show-toplevel")
    return os.path.realpath(top.strip()) if top and top.strip() else None


def tidy_reap(repo, branches, root=None, dry=False, env=None):
    """Remove clean idle worktrees for branches; branch kept, reflog tips pinned."""
    if isinstance(branches, str): branches = [branches]
    branches = {str(b).strip() for b in branches if b and str(b).strip()}
    repo = tidy_repo_of(repo, env)
    if not repo or not branches: return []
    c0, r0 = env.gather(root), pathlib.Path(root) if root is not None else env.root
    taken = list((r0 / "taken").glob("*.md")) if (r0 / "taken").is_dir() else []
    c = {**c0, "stems": [p.stem for p in taken], "texts": [env.read(p) for p in taken]}
    porcelain, removed = env.gq(repo, "worktree", "list", "--porcelain") or "", []
    for block in (b for b in porcelain.split("\n\n") if b.strip()):
        lines = block.splitlines()
        wtp = next((l[9:].strip() for l in lines if l.startswith("worktree ")), ""); ref = next((l[7:].strip() for l in lines if l.startswith("branch ")), "")
        if not wtp or not ref.startswith("refs/heads/"): continue
        br = ref.removeprefix("refs/heads/")
        if br not in branches: continue
        rp = os.path.realpath(wtp)
        if rp == os.path.realpath(repo) or not os.path.isdir(rp) or os.path.islink(wtp) or rp in {os.path.realpath(x) for x in c["cwds"]}: continue
        info = tidy_wt(pathlib.Path(rp), env=env)
        if not info or info["branch"] != br or info["dirty"] or info["busy"] or tidy_busy(pathlib.Path(rp), c, env): continue
        size = env.du(rp)
        if dry: removed.append((rp, size)); continue
        tips = env.reflog_tips(info["repo"] or repo, pathlib.Path(rp))
        if tips is None or (tips and not env.pin(info["repo"] or repo, pathlib.Path(rp).name, tips)): continue
        if env.niced("git", "-C", info["repo"] or repo, "worktree", "remove", str(rp))[0]: continue
        removed.append((rp, size))
    if removed and not dry: env.niced("git", "-C", repo, "worktree", "prune")
    return removed
