"""Same-project box groups: claim compatible queued briefs, open their worktrees, and close each grouped run.
The runner module arrives through configure(); the queue scan only claims briefs this lane could take itself."""
import logging, os, re, time
from swarm.core import brief as _brief, pools, queue as _queue, settings
from swarm.core.execute import CommitError
from . import outputs
from .pins import kind_prefix
_log = logging.getLogger(__name__)
_run = None


def configure(run_module=None):
    global _run
    if run_module is not None: _run = run_module


def group_max_jobs():
    """Most briefs in one sequenced box run, capped so one box cannot monopolise the queue."""
    try: n = int(settings.get("sandbox.group_max", pools.R))
    except (TypeError, ValueError): n = 3
    return max(1, min(6, n))


def group_key(cwd, body="", opts=None, tid=""):
    private = _run.brief_private(body or "", opts or {}, tid)
    return _queue.box_project_key(cwd, private, _run.git)


def _risky(tid):
    return str(tid or "").startswith(("rb-", "rbb-", "res-", "resb-", "split-", "hamster-rv")) or kind_prefix(tid, "land") or kind_prefix(tid, "solo")


def _entry(f):
    try: _text, headers, body = _run._read_brief_entry(f)
    except (OSError, ValueError): return None
    if not headers.get("cwd"): return None
    return headers, body, _brief.options(headers)


def _plain(tid, opts):
    tid = str(tid or "")
    base = _run.base(tid)
    return bool(base) and not _risky(base) and not _risky(tid) and _queue.box_groupable_options(opts)


def _eligible(lane, f, key0, stuck=False):
    try:
        age = time.time() - f.stat().st_mtime
        if age < 5: return None
    except OSError: return None
    got = _entry(f)
    if not got: return None
    headers, body, opts = got
    cwd, want = headers["cwd"], headers.get("lane", "any")
    if want not in ("any", lane) or not _plain(f.stem, opts): return None
    rv = _run.base(f.stem).startswith("rv")
    try:
        if rv: cwd, body = _run.rv_retarget(f.stem, cwd, body, opts)
    except Exception: return None
    if not os.path.isdir(cwd): return None
    if group_key(cwd, body, opts, f.stem) != key0: return None
    if pools.LANES.get(lane, (None, None, False))[2] and _run.public_start_reason(f.stem, cwd, body, opts): return None
    if _run.host_only(f.stem, opts, cwd, body, lane): return None   # no box can run it, so it joins no box group
    if time.time() < _run.cooling.get(f.stem, 0) or _run.skip_reason(f.stem, cwd, body, commit=opts.get("commit", "")): return None
    if lane in _run.tried.get(_run.base(f.stem), ()) or lane in _run.fast_tried.get(_run.base(f.stem), ()): return None
    if rv and _run.same_model(f.stem, lane, age): return None
    try:
        L = pools.R["lanes"].get(lane, {}); tier = _run.tier_of(f)
        mine, _diff = _run.lane_brief_mine(lane, want, f.stem, cwd, body, opts, rv, tier, age, bool(L.get("pinned_only")), stuck)
        if not mine or pools.over_go(lane, f.stem, want, cwd, body, opts, rv, tier, age): return None
    except Exception: return None
    return {"id": f.stem, "cwd": cwd, "brief": body, "opts": opts, "file": f}


def group_claim(lane, primary, most=None):
    """Atomically move up to most-1 compatible queued briefs into taken/ beside primary; [] when grouping is off or unsafe."""
    most = group_max_jobs() if most is None else most
    if most <= 1 or _run.draining() or not _plain(primary.get("id"), primary.get("opts") or {}): return []
    try: key0 = group_key(primary["cwd"], primary.get("brief", ""), primary.get("opts") or {}, primary["id"])
    except Exception: return []
    out = []
    try: stuck = _run.stuck_s() > 30
    except Exception: stuck = False
    try: writes = _run.write_files(primary.get("opts") or {}, primary.get("brief", ""))
    except Exception: return []
    try: files = sorted(_run.QUEUE.glob("*.md"), key=lambda f: (f.stat().st_mtime, f.name))
    except OSError: files = list(_run.QUEUE.glob("*.md"))
    for f in files:
        if len(out) >= most - 1: break
        try: task = _eligible(lane, f, key0, stuck)
        except Exception: continue
        try:
            if not task or _run.write_targets(task): continue
        except Exception: continue
        try: task_writes = _run.write_files(task["opts"], task["brief"])
        except Exception: continue
        if writes & task_writes: continue
        try: f.rename(_run.TAKEN / f.name)
        except OSError: continue   # another worker won it, or intake replaced it: either way it is not ours
        task["file"] = _run.TAKEN / f.name
        try: task["key"] = _run.repo_slot(task["cwd"], False, task["opts"], task["id"], task.get("brief", ""))[1]
        except Exception:
            group_release([task]); continue
        writes |= task_writes
        out.append(task)
    return out


def group_release(tasks):
    """Put claimed briefs back when the box never returned their individual results."""
    for task in tasks or ():
        try:
            f = task.get("file")
            if f and f.exists(): _run.move(f, _run.QUEUE)
        except Exception as exc:
            _log.debug("box group release failed id=%s: %s", task.get("id", "-"), type(exc).__name__)


def group_open(lane, tasks):
    """Give every claimed brief the worktree/branch a solo run would have; briefs whose tree cannot open go back."""
    opened = []
    for task in tasks:
        try:
            cwd, tree = _run.worktree(task)
            if not tree: raise RuntimeError("no git worktree")
            task["cwd"], task["tree"] = cwd, tree
            try: task["git_repo"] = _queue.git_repo(cwd)
            except Exception: task["git_repo"] = ""
            path = tree[1]
            task["start"] = _run.git(path, "rev-parse", "HEAD")
            shared = task["shared"] = _run.main_worktree(path)
            if shared and os.path.realpath(shared) == os.path.realpath(path): task["shared"] = shared = None
            task["shared_head"] = _run.git(shared, "rev-parse", "HEAD") if shared else None
            task["shared_state"] = _run.shared_snapshot(shared) if shared else None
            start = time.time(); task["t_start"] = start
            _run.note(lane, task["id"], "start"); _run._task_open(lane, task)
            try: (_run.ROOT / "live" / f"{task['id']}.start").write_text(f"{start}\n")
            except OSError: pass
        except Exception:
            group_release([task]); continue
        opened.append(task)
    return opened


def group_finish(lane, specs, results, provider, did, skip=(), keys=()):
    """Apply each non-primary result to its own worktree and send it through the normal job finish path.
    A patch that does not apply, or that puts one of keys in a file, leaves no commit. skip: member ids whose result already landed through on_result; they are never finished twice nor released."""
    byid = {str(r.get("id")): r for r in results or ()}
    closed = []
    for spec in (specs or ())[1:]:
        if str(spec.get("id")) in skip: continue
        task, res = spec.get("task"), byid.get(str(spec.get("id")))
        if not task: continue
        if res is None:
            group_release([task]); continue
        try:
            tid, tree, start = task["id"], task.get("tree"), task.get("t_start") or time.time()
            rc, text, patch, files = res.get("rc", 125), _run.scrub(res.get("log") or ""), res.get("patch") or b"", res.get("files") or b""
            log = _run.OUT / f"{tid}.{lane}.log"
            log.write_text(f"sandbox {provider} {did} rc={rc}\n{text}")
            task["box_id"] = did
            _run.note(lane, tid, "sandbox", provider, did, f"rc={rc}")
            task["model_eff"], task["variant_eff"] = spec.get("model"), spec.get("variant")
            _run.write_settings(lane, task, spec.get("model"), spec.get("variant"), "agent37" if provider == "ssh" else provider)
            if files:
                outputs.extract_files(files, _run.OUT / f"{tid}.files")
            patch_err = ""
            if patch.strip():
                patch_err = outputs.apply_patch(tree[1], patch, keys, _run.reset_tree)
                (_run.OUT / f"{tid}.patch").write_bytes(patch)
                if patch_err: _run.note(lane, tid, "group patch apply failed", patch_err)
            if tree and _run.git(tree[1], "status", "--porcelain"):
                own_msg = (((res.get("refs") or {}).get("own") or {}).get("message")) or ""
                _run.commit_all(tree[1], task, own_msg or f"sandbox result of {tid}")
            changed = bool(tree and _run.git(tree[1], "rev-parse", "HEAD") != task.get("start"))
            blocked, bline = ("", "")
            if rc == 0 and not _run.base(tid).startswith(("rv", "split-")) and not ((res.get("refs") or {}).get("moved")):
                blocked, bline = _run.blocked_report(text, tree, task.get("start") or start, box=True)
            if blocked:
                try: _run.BOX_FAILS[tid] = 2
                except Exception as exc:
                    _log.debug("box group blocked memory update failed id=%s: %s", tid, type(exc).__name__)
                if blocked == "all":
                    try: _run.reset_tree(tree[1], task.get("start") or start)
                    except Exception as exc:
                        _log.debug("box group reset_tree failed id=%s: %s", tid, type(exc).__name__)
                    (_run.OUT / f"{tid}.patch").unlink(missing_ok=True)
                _run.note(lane, tid, "offload blocked, needs host", bline[:200])
                _run._finish(lane, task, "fail blocked", bline[:200] or "blocked", log.name, start, slot_release=False)
                closed.append(tid); continue
            final = "" if changed else _run.land_ready.final_message(text)
            verdict = _run.land_ready.review_outcome(final)[0] if re.match(r"(?i)^\W*VERDICT\b", final or "") else None
            if verdict: task["review_verdict"] = verdict
            state = f"fail rc={rc}" if rc != 0 else "fail box-patch" if patch_err else "ok"
            if rc != 0 and _run.model_tool_run(task, lane):
                if _run.box_free_limit(lane, task, tree, provider, _run.free_limit_line(text, lane, spec.get("model"), rc)): state = "requeued"
                elif _run.quota_check(task, lane, text, rc, spec.get("model")): state = "quota"
            detail = patch_err if patch_err else _run.receipt(task, tree, lane, state)
            _run._finish(lane, task, state, detail, log.name, start, slot_release=False)
            closed.append(tid)
        except outputs.KeyInResult: raise   # the whole run is refused, as for a key found before anything is applied
        except CommitError as e:
            try:
                _run.note(lane, task.get("id", "-"), "commit failed, work left in worktree", str(e)[:160])
                _run._finish(lane, task, "fail commit", str(e)[:160], log.name, task.get("t_start") or time.time(), slot_release=False)
                closed.append(task.get("id"))
            except Exception as e2:
                _run.note(lane, task.get("id", "-"), "box group commit failure close failed", str(e2)[:120])
            group_release([task])
        except Exception as e:
            try: _run.note(lane, task.get("id", "-"), "box group finish failed", str(e)[:120])
            except Exception as exc:
                _log.debug("box group finish failure note failed id=%s: %s", task.get("id", "-"), type(exc).__name__)
            group_release([task])
    return closed
