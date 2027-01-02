"""One job's execution and the lane worker loop: sessions, media, prompt/framing, host and box runs, receipts, closing; runner helpers and moved finish code arrive through configure(); never imports the runner."""
import logging
import datetime as dt, functools, itertools, json, os, pathlib, re, shutil, signal, subprocess, sys, tempfile, threading, time
from swarm.core import brief as _brief_mod
from swarm.core import causes as _causes
from swarm.core import clean as _clean
from swarm.core import config as _config
from swarm.core import execute as _execute
from swarm.core import needs
from swarm.core.jobproc import ResSampler, _proc_stat, cgroup_dir, cgroup_stats, job_popen, scope_name, scope_oom, scope_rc, tree_stats  # noqa: F401
from swarm.core import paths as _paths
from swarm.core import pools, prompt
from swarm.core import receipt as _receipt_mod
from swarm.core import settings
from swarm.core import telemetry_parse as _tp
from swarm.core import tools
from swarm.core.landing import state as _landing_state
GIT_TIMEOUT = 120
WORKTREE_ADD_TIMEOUT = 600  # Large checkouts can exceed two minutes with Git's initializing lock held.
_run = None
def configure(run_module=None):
    global _run, ROOT, OUT, QUEUE, DONE
    if run_module is not None:
        _run = run_module
        ROOT, OUT, QUEUE, DONE = run_module.ROOT, run_module.OUT, run_module.QUEUE, run_module.DONE
def _lane_conf(lane):
    return pools.R.get("lanes", {}).get(lane, {})
def write_settings(lane, task, model=None, variant=None, where_run="local"):
    try:
        L = pools.R["lanes"].get(lane, {}); now = time.time(); opts = task.get("opts") or {}
        b = pools.boost_of(L, now) if tools.of(L).any_model else None; pin = opts.get("model") or None
        rec = {"job": task["id"], "lane": lane, "started": task.get("t_start") or now, "model_eff": model,
               "boost": int(bool(b) and model == b.get("model")), "variant": variant,
               "speed": opts.get("speed") or None, "model_pin": pin if pin == model else None,
               "frame": task.get("frame_name"), "templates": task.get("template_arms") or {},
               "prompt_version": task.get("prompt_version") or None, "routing_version": task["routing_version"] if "routing_version" in task else (_config.version() or None),
               "surge": int(str(task.get("id", "")).startswith("surge-")),
               "codemode": int(bool(task.get("codemode"))), "spotlight": int(bool(task.get("spotlight"))),
               "cap": pools.eff_cap(lane), "running": pools.active.get(lane, 0),
               "price_mult": _run.window_of(L, now)["price_mult"], "load": round(os.getloadavg()[0], 2), "where_run": where_run,
               "host_reason": (task.get("host_reason") or "other") if where_run == "local" else None,
               "group_id": (task.get("group_id") or "") if where_run != "local" else None, "setup_s": task.get("setup_s") if where_run != "local" else None,
               "git_repo": task.get("git_repo") or "",
               "campaign": opts.get("campaign") or None}
        try:   # who bills this run and at what settings, as sent (telemetry.fill prefers these over today's routing)
            tm = _run.telemetry
            meta = tm.lane_meta(lane, L)
            think = tm.thinking_level(L, variant, model, L.get("tool"))
            rec.update({k: meta[k] for k in ("provider_key", "route", "billing", "plan_usd")}, plan_name=tm.plan_name(meta["provider_key"], meta["billing"], meta["plan_usd"], meta["plan_period"]),
                       effort=think, fast=int("fast" in (rec["speed"], variant) or str(model or "").endswith("-fast")))
        except Exception as exc: logging.getLogger(__name__).debug("settings telemetry meta failed: %s", type(exc).__name__)
        _write_json(OUT / f"{task['id']}.{lane}.json", rec)
    except Exception as exc: logging.getLogger(__name__).debug("settings write failed: %s", type(exc).__name__)

def _write_json(p, rec):
    from swarm.core.config import write_atomic
    write_atomic(p, json.dumps(rec))
def _scrub_files(tid):
    """Scrub every text file a finished job left in OUT: log, session export, record, receipt, patch and outputs."""
    for top in (f for f in OUT.iterdir() if f.name.startswith(f"{tid}.")):
        for p in (top.rglob("*") if top.is_dir() else [top]):
            try:
                if not p.is_file() or p.is_symlink(): continue
                raw = p.read_text(errors="strict")
            except (OSError, UnicodeDecodeError): continue
            if (clean := pools.scrub(raw)) != raw: p.write_text(clean)
def _patch_settings(tid, lane, **fields):
    p = OUT / f"{tid}.{lane}.json"; rec = json.loads(p.read_text()); rec.update(fields); _write_json(p, rec)
def note_shas(tid, lane, base, head):
    try: _patch_settings(tid, lane, base_sha=base, head_sha=head)
    except Exception as exc: logging.getLogger(__name__).debug("note shas failed: %s", type(exc).__name__)
def _stamp_tests(lane, task):
    """Copy the gate's tests stamps from the task into the job's settings record (ingest fills jobs from it)."""
    if not task.get("tests_started") and not task.get("tests_ended"): return
    try: _patch_settings(task["id"], lane, tests_started=task.get("tests_started"), tests_ended=task.get("tests_ended"))
    except Exception as exc: logging.getLogger(__name__).debug("stamp tests failed: %s", type(exc).__name__)
def note_resources(tid, lane, mem_kb, cpu_s, cwd):
    if not mem_kb and not cpu_s: return
    try: _patch_settings(tid, lane, mem_peak_kb=int(mem_kb) or None, cpu_s=round(cpu_s, 3) or None, cwd=None if str(cwd) in _run.SHARED else str(cwd), ended=time.time())
    except Exception as exc: logging.getLogger(__name__).debug("note resources failed: %s", type(exc).__name__)
def _release(lane, task, *, look=True, move_to=None):
    with pools.lock:
        pools.active[lane] -= 1
        if look: pools.look_after.pop(lane, None)
        try: _run.running.remove(task["key"])
        except (ValueError, KeyError): pass
        if move_to is not None: _run.move(task["file"], move_to)
def _cont_target(task):
    return DONE if (QUEUE / f"{_paths.fit_id('', task['id'], '-cont')}.md").exists() else QUEUE
MODEL_NOT_FOUND = re.compile(r"(?im)^\s*(?:error\s*:\s*)?model not found\b")
def _mark_model_lane(lane, task):
    now = time.time()
    with pools.lock:
        fresh = pools.lane_stops.get(lane, 0) <= now; pools.lane_stops[lane] = max(pools.lane_stops.get(lane, 0), now + 900)
    if fresh: note(lane, "-", "model not found: lane stopped 15 min", str(task.get("model_eff") or ""))
def _tokens(fresh=None, cached=None, output=None, reasoning=None):
    return dict(fresh=fresh, cached=cached, output=output, reasoning=reasoning)
def _last_box(rx, text, start, end, idx):
    ms = rx.findall(text)
    return ms[-1] if ms and start - 120 <= int(ms[-1][idx]) <= end + 60 else None
def _receipt_facts(lane, task, start, end, out_dir, log):
    job = str(task.get("id", "")); L = _lane_conf(lane)
    sd, ed = dt.datetime.fromtimestamp(start, dt.timezone.utc), dt.datetime.fromtimestamp(end, dt.timezone.utc)
    rec = _tp.settings_of(job, lane, sd, root=ROOT) if job else None
    if not rec:
        try:
            fb = json.loads((pathlib.Path(out_dir or OUT) / f"{job}.{lane}.json").read_text())
            fs = float(fb.get("started")) if isinstance(fb, dict) and fb.get("started") is not None else None
            rec = fb if isinstance(fb, dict) and (fs is None or abs(fs - start) <= 120) else {}
        except (OSError, ValueError, TypeError): rec = {}
    raw = task.get("tokens") or task.get("usage"); rt = rec.get("tokens")
    pick = lambda d: _tokens(**{k: d.get(k) for k in _receipt_mod.TOKEN_FIELDS})
    tokens = pick(raw) if isinstance(raw, dict) else pick(rt) if isinstance(rt, dict) else None
    if tokens is None and any(rec.get(k) is not None for k in ("fresh", "cached", "output", "reasoning", "tok_in_fresh", "tok_output", "tok_cache_read", "tok_reasoning", "input_tokens", "output_tokens")):
        tokens = _tokens(rec.get("fresh", rec.get("tok_in_fresh", rec.get("input_tokens"))), rec.get("cached", rec.get("tok_cache_read")),
                         rec.get("output", rec.get("tok_output", rec.get("output_tokens"))), rec.get("reasoning", rec.get("tok_reasoning")))
    d = _tp.box_line(job, lane, sd, ed, root=ROOT) if job else None
    sq = _tp.log_totals(job, lane, _lane_conf(lane).get("tool"), root=ROOT) if job else None
    lname = log or f"{job}.{lane}.log"
    try: u = _tp.oc2_usage((pathlib.Path(out_dir or OUT) / lname).read_text(errors="replace")) if job and d is None else None
    except OSError: u = None
    ltext = _execute.log_text(lname, out_dir) if job and d is None else ""
    if d: tokens = _tokens(d["in"], d["cache"], d["out"], d.get("reason"))
    elif x := _last_box(_tp.BOX_TOKENS_RE, ltext, start, end, 10): tokens = _tokens(int(x[0]), int(x[2]), int(x[1]), int(x[5] or 0))
    elif u: tokens = _tokens(u["inp"], u["cache"], u["out"] + u["reason"], u["reason"])
    if sq: tokens = _tokens(sq[1], 0, sq[2], 0)
    cost = task.get("cost_usd", task.get("cost")); csrc = task.get("cost_source") or rec.get("cost_source") or ""
    if cost is None: cost = rec.get("cost_usd")
    if cost is None and sq: cost, csrc = sq[0], "reported"
    mr = _tp.media_receipt(job, root=ROOT) if job else None
    ch = (mr.get("settled_charge_usd") if mr.get("settled_charge_usd") is not None else mr.get("booked_usd")) if mr else None
    if isinstance(ch, (int, float)) and not isinstance(ch, bool) and ch > 0:
        before = cost or 0.0; cost = before + float(ch)
        if not before or csrc in ("plan", "free", "unknown"): csrc = "reported" if mr.get("charge_source") in ("response", "cache") else "estimated"
    if cost is None:
        if tokens and any(v is not None for v in tokens.values()):
            c, cs, _lst = _tp.job_cost(L, (tokens.get("fresh") or 0) + (tokens.get("cached") or 0), tokens.get("output") or 0, u["cost"] if u else None)
            if cs != "unknown": cost, csrc = c, csrc or cs
    mem = task.get("mem_kb", task.get("mem_peak_kb", task.get("peak_mem_kb"))) or rec.get("mem_peak_kb") or rec.get("mem_kb"); cpu = task.get("cpu_s") or rec.get("cpu_s")
    br = _tp.box_res(job, lane, sd, ed, root=ROOT) if job else None
    if br: mem, cpu = mem or br.get("box_mem_peak_kb"), cpu or br.get("box_cpu_s")
    elif x := _last_box(_tp.BOX_RES_RE, ltext, start, end, 2): mem, cpu = mem or int(x[0]) or None, cpu or float(x[1]) or None
    q = task.get("queued", task.get("queued_at", task.get("t_queued")))
    q = float(q) if isinstance(q, (int, float)) and not isinstance(q, bool) else None
    if q is None:
        try: q = pathlib.Path(task["file"]).stat().st_mtime if task.get("file") else None
        except OSError: pass
    return dict(queued=q, tokens=tokens or dict.fromkeys(_receipt_mod.TOKEN_FIELDS), cost_usd=cost, cost_source=str(csrc or ""),
                mem_kb=int(mem) if mem else None, cpu_s=float(cpu) if cpu else None)
def _crss_has(name, timeout, default):
    try:
        r = _run.recipient.run_notice([_run.CRSS, "ls", "--json"], strict=True, capture_output=True, text=True, timeout=timeout)
        if r.returncode: return default
        return any(s.get("name") == name for s in json.loads(r.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError): return default
def _crss_own(name, cwd):
    try: r = _run.recipient.run_notice([_run.CRSS, "ls", "--json"], strict=True, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError): return True
    try: return bool(r.returncode) or next((not s.get("dir") or not cwd or os.path.realpath(s["dir"]) == os.path.realpath(cwd) for s in json.loads(r.stdout) if s.get("name") == name), True)
    except (ValueError, TypeError, AttributeError, KeyError): return True
def keeps_session(task):
    return str((task.get("opts") or {}).get("keep", "")).strip().lower() == "yes"
def session_live(name):
    """True when crss lists session `name`, or the list cannot be read: never start work beside a session that may be up."""
    return bool(name) and _crss_has(name, 60, True)
def _crss(*args, **kw):
    return _run.recipient.run_notice([_run.CRSS, *args], strict=True, **kw)
def session_receipt(task, tree, start):
    """None when the session job's receipt exists, else which receipt is missing: check: passes, or output: exists and is newer than start, or (neither header) the job branch has a new commit."""
    o = task.get("opts") or {}; where = tree[1] if tree else task.get("cwd", ""); check, output = o.get("check"), o.get("output"); missing = []
    if check:
        env = _run.check_env(); rc2, text = _run.run_check_box(check, where, env)
        if rc2 != 0:
            task["check_tail"] = (text or "").strip()[-160:]
            if rc2 is not None and tree and _run.check_fails_on_base(tree, check, env, rc2, text):
                task["check_base_failed"] = (text or "").strip()[-160:]
            else:
                missing.append(f"check command failed (rc={rc2})" if rc2 is not None else f"check command failed: {text[:80]}")
    if output:
        p = pathlib.Path(os.path.expanduser(output)); p = p if p.is_absolute() else pathlib.Path(where) / p
        try:
            if not (p.exists() and p.stat().st_mtime > start):
                missing.append(f"output file {output} is missing" if not p.exists() else f"output file {output} is older than the job start")
        except OSError: missing.append(f"output file {output} is missing")
    if check or output: return "; ".join(missing) if missing else None
    if tree:
        raw = git(tree[1], "rev-list", "--count", f"{task.get('start') or tree[3]}..HEAD")
        return f"no new commit on branch {tree[2]}" if not (raw and raw.isdigit() and int(raw) > 0) else None
    head = git(where, "rev-parse", "HEAD") if where else None
    if task.get("start") and head and head != task["start"]: return None
    return "no new commit on the job branch"
def run_session(lane, task, tree, brief, limit, name):
    """Run a `session: NAME` brief as an interactive crss session; ok requires a receipt, idle without one gets one reminder, then no_receipt."""
    tid = task["id"]; opts = task.get("opts") or {}; log = OUT / f"{tid}.{lane}.log"; bf = ROOT / "live" / f"{tid}.brief"
    try: bf.parent.mkdir(exist_ok=True); bf.write_text(brief); log.write_text("")
    except OSError as e: return f"fail session setup {e}", "-", log.name
    rc, owned, state = None, False, None; started = time.time(); t_start = task.get("t_start") or started
    record = OUT / f"{tid}.sessionname"
    record.unlink(missing_ok=True)
    taken = _crss_has(opts.get("session") or name, 30, False)
    if taken and not _crss_own(name, task.get("cwd", "")):
        base = f"{name}-{task['id']}"; name = base; i = 2; taken = False
        while _crss_has(name, 30, False): name = f"{base}-{i}"; i += 1
    try:
        if taken: log.write_text(f"session {name} already exists\n")
        else:
            r = _crss("spawn", name, task["cwd"], "--brief", str(bf), capture_output=True, text=True)
            if r.returncode:
                log.write_text((r.stdout + r.stderr)[-4000:]); rc = r.returncode; taken = "already exists" in (r.stdout + r.stderr)
            else:
                owned = True
                if name != opts.get("session"):
                    try: record.write_text(name + "\n")
                    except OSError: pass
                if keeps_session(task): task["kept"] = True
                SESSIONS[tid] = (lane, task, tree, name)
                w = _crss("wait", name, "--timeout", str(max(1, int(limit))))
                rc = 0 if w.returncode == 0 else 124 if w.returncode == 1 else max(2, w.returncode)
                if rc == 0:
                    for reminder in (True, False):
                        missing = session_receipt(task, tree, t_start)
                        if not missing or not reminder: break
                        _crss("send", name, f"Missing receipt: {missing}. Finish the work, leave the receipt, then stop.", capture_output=True)
                        left = limit - (time.time() - started)
                        if left > 0: _crss("wait", name, "--timeout", str(max(1, int(left))))
                    state = "ok" if not missing else "fail no_receipt"
        if owned: log.write_text(_crss("peek", name, capture_output=True, text=True).stdout or "")
    finally:
        SESSIONS.pop(tid, None); bf.unlink(missing_ok=True)
        if owned and not keeps_session(task): _crss("reap", name, "--force", capture_output=True)
    if taken: state = "stopped"
    elif state is None: state = "ok" if rc == 0 else f"fail rc={rc}"
    if pools.STOPPING[0]: return state, "-", log.name
    if cancel_requested(tid): return "cancelled", "-", log.name   # no WIP commit, no continuation
    dirty = bool(tree and (git(tree[1], "status", "--porcelain") or ""))
    if tree and not taken and not task.get("kept") and (state != "ok" or dirty):
        try: _execute.save_wip(lane, task, tree, "session timed out, continue" if rc == 124 else "session uncommitted work, continue" if state == "ok" else "session failed, continue", rc)
        except _execute.CommitError as e: return "fail commit", str(e)[:160], log.name
    return state, _execute.receipt(task, tree, lane, state), log.name
def media_step(lane, task, tree, cwd):
    """Run a brief's `media:` block on the host first into the worktree and stage it for a box; returns a failure tuple or None."""
    spec = (task.get("opts") or {}).get("media")
    if not spec: return None
    media_jobs = _run.media_jobs; o = task.get("opts") or {}; tid = task["id"]; dest = None; path = tree[1] if tree else None
    if tree:
        try: parsed = media_jobs.parse_spec(spec)
        except Exception: parsed = None
        if parsed and not any(parsed.get(k) for k in ("out", "dest", "output")): dest = pathlib.Path(path) / f"{tid}{media_jobs.EXT[parsed['kind']]}"
    try: receipt = media_jobs.fetch(tid, spec, cwd=path or cwd, out_dir=OUT, dest=dest, root=ROOT)
    except Exception as e: return "fail media: " + pools.scrub(str(e))[:200], "-", "-"
    art = receipt.get("artifact"); task["media_receipt"], task["media_artifact"] = receipt, art
    if tree and o.get("where") != "host":
        try: rel = pathlib.Path(art).resolve().relative_to(pathlib.Path(path).resolve()).as_posix() if art else None
        except (OSError, ValueError): rel = None
        if not rel: return "fail media: artifact is not inside the job's worktree, so a box job cannot ship it", "-", "-"
        only = f":(literal){rel}"
        if git(path, "add", "-f", "--", only) is None: return "fail media: artifact could not be staged for the box", "-", "-"
        if git(path, "status", "--porcelain", "--", only) and git(path, "commit", "-qm", f"media artifact for {tid}", "--", only) is None:
            return "fail media: artifact could not be committed for the box", "-", "-"
        task["start"] = git(path, "rev-parse", "HEAD") or task.get("start")
    return None
def job_fixed(public_only=False):
    """The job-independent prompt rules, placed before job-specific text so prompts share a cache prefix."""
    rules = str(settings.get("site.job_rules", pools.R) or "").strip()
    t = ("\nDo what was asked in full. Add no hook, guard, gate, lint, block or safety check the brief does not ask for. Slimming cards, lessons, memory or transcripts deletes or keeps text and never turns it into a check. A reviewer reports an unasked added check as a finding."
         "\n" + (rules + " " if rules else "") + "Run the narrowest test that proves your change, not the whole suite. Name the test files on the command line (a bare pytest collects everything)."
         "\nFull suites never run on this host: `boxrun . 'uv run --frozen python -m pytest tests -q -n 8 -p no:cacheprovider'`; targeted test files may run locally, and a job already on a box runs it there directly."
         "\nIn your final result name the commit sha, the exact test command you ran and what you did not run.")
    line = _run.routing.public_only_line(public_only)
    return t + (f"\n{line}" if line else "")
def job_local(limit, tree=None, brief="", output=""):
    """The job-specific closing lines: the run clock and the report/commit path."""
    return (f"\nThis run ends after {limit // 60} minutes: commit each finished fix at once and write the report before then."
            + _run.report_commit_line(tree, brief, output))
def job_tail(limit, public_only=False, tree=None, brief=""):
    """The closing lines every job prompt carries: the run clock, the report/uv rules, and, on a public-only lane, the worktree guard."""
    return job_local(limit, tree, brief) + job_fixed(public_only)
def job_prompt(framed, cwd, tree, limit, public_only, brief, fixed_tail=None, output="", kind=""):
    """Assemble a job prompt with fixed text first (search rules, fixed tail) and job-specific text last (brief, context, clock/path)."""
    output = output or _run.telemetry.report_name(brief or "") or ""
    fixed = _run.search_hygiene() + (job_fixed(public_only) if fixed_tail is None else fixed_tail)
    text = fixed + framed + _run.frame_context(cwd, tree) + job_local(limit, tree, brief, output)
    if kind == "review":
        vline = _run.sr.VERDICT_LINE.strip()
        if text.rstrip().splitlines()[-1:] != [vline]: text = text.rstrip("\n") + "\n" + vline + "\n"
    return _run.routing.redact(text, pools.R)
def _wrap_cmd(cmd, tool, unit=None, mem=None):
    if not tools.of(tool).checkout: return cmd
    c = ["nice", "-n", "10", *(["ionice", "-c3"] if shutil.which("ionice") else []), *cmd]
    return ["systemd-run", "--user", "--scope", "-q", "--unit", unit, "-p", f"Slice={_run.JOB_SLICE}", "-p", f"MemoryMax={mem}", "-p", "MemorySwapMax=0", "-p", "OOMPolicy=continue", *c] if unit else c
def _job_env(env, tid):
    env.update(SWARM_JOB=str(tid), PYTEST_XDIST_AUTO_NUM_WORKERS="2", OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="2", MKL_NUM_THREADS="2", UV_CONCURRENT_BUILDS="2")
    return env
def _record_model(lane, task, model, variant, L):
    task["model_eff"] = model or L.get("model")
    write_settings(lane, task, task["model_eff"], variant or L.get("variant"), "local")
def _job_type(tid, brief):
    """The job's brief type as telemetry will record it, when the runner is wired; None keeps an untyped canary filter fail closed."""
    try:
        tm = getattr(_run, "telemetry", None) if _run is not None else None
        return tm.brief_type(str(tid or ""), brief or "") if tm is not None else None
    except Exception: return None


def _spotlight_env(cwd):
    """Env of an armed spotlight job: the OpenCode 1.x plugin by absolute path (only this job's process loads it), the clone as ROOT,
    the log and STOP under the swarm directory; the service from spotlight.url and spotlight.key; SPOTLIGHT_ALL stays unset."""
    clone = str(pathlib.Path(cwd).resolve())
    swarm_dir = _run.ROOT if (_run is not None and getattr(_run, "ROOT", None)) else _paths.ROOT
    env = {"SPOTLIGHT_ROOT": clone, "SPOTLIGHT_LOG": str(pathlib.Path(swarm_dir) / "spotlight.jsonl"),
           "SPOTLIGHT_STOP": str(pathlib.Path(swarm_dir) / "spotlight.STOP")}
    for name, key in (("SPOTLIGHT_URL", "spotlight.url"), ("SPOTLIGHT_KEY_FILE", "spotlight.key")):
        if value := settings.get(key): env[name] = value
    return env


def _job_pair_dedupe(env, task, cwd):
    """When the job's repo carries a byte-identical CLAUDE.md/AGENTS.md pair, drop that CLAUDE.md from the opencode job config's
    instructions: opencode discovers AGENTS.md itself, so the pair loads once, and a pair with any different text keeps both files."""
    tree = task.get("tree") or (None,)
    root = (tree[1] if len(tree) > 1 and tree[1] else (tree[0] if tree and tree[0] else cwd)) or cwd
    try: entries = pools.claude_entries_without_identical(root, cwd)
    except OSError: return
    if entries is None: return
    try:
        cfg = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        ins = cfg.get("instructions")
        if not isinstance(ins, list) or "CLAUDE.md" not in ins: return
        out, done = [], False
        for x in ins:
            if x == "CLAUDE.md":
                if not done: out.extend(entries); done = True
            else: out.append(x)
        cfg["instructions"] = out
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
    except (ValueError, TypeError): pass

def _opencode_attempt(L, ta, env, task, cwd, brief):
    opts = task.get("opts", {})
    model, variant = (ta["model"], opts.get("variant") or L.get("variant")) if ta else pools.pool_model(L, opts)
    box = bool(task.get("box_only") or task.get("box_id") or task.get("ssh_only") or opts.get("where") in ("box", "sandbox", "sandbox-or-local", "agent37"))
    jtype = _job_type(task.get("id"), task.get("brief") or brief)
    cm = pools.codemode_arm(L, task.get("id"), box=box, jtype=jtype)
    task["codemode"] = 1 if cm else 0
    repo = pathlib.Path((task.get("tree") or (None,))[0] or task.get("cwd") or cwd or "").name
    sp = None if cm else pools.spotlight_arm(L, task.get("id"), repo, jtype, box=box)
    task["spotlight"] = 1 if sp else 0
    if "key" in L: env.pop("OPENCODE_API_KEY", None); env.setdefault("XDG_CONFIG_HOME", _paths.job_config_home())   # public-only jobs keep their clean one
    env.update(pools.pool_env_attempt(L, ta, codemode=bool(cm), tid=task.get("id")))
    if not (task.get("box_only") or task.get("box_id") or opts.get("where") in ("box", "sandbox", "agent37")): _job_pair_dedupe(env, task, cwd)   # an identical CLAUDE.md/AGENTS.md pair loads once, never twice; an Agent37 box cannot see host paths
    if sp:
        env.update(_spotlight_env(cwd))
        try:
            cfg = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
            if isinstance(cfg, dict):
                cfg["plugin"] = [str(pools.SPOTLIGHT_PLUGIN)]
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
        except (ValueError, TypeError): pass
    job = tools.Job(tools.of(L), L, brief, id=task.get("id"), cwd=cwd, brief=task.get("brief") or brief, opts=opts, env=env, model=model, variant=variant, json_log=bool(task.get("token_cap")),
                    batch={"bin": cm["bin"], "prompt": cm.get("batch") or pools.CODEMODE_BATCH} if cm else None)
    return model, variant, tools.of(L).command(job), env
def _tool_job(lane, task, cwd, prompt, limit, env):
    """What an adapter of a tool that runs its own model may use (docs/ADAPTERS.md)."""
    L = _lane_conf(lane); tool = tools.of(L); tid, body, opts = task["id"], task["brief"], task.get("opts") or {}
    def skip():
        why = _run.skip_reason(tid, task["cwd"], body, commit=opts.get("commit", ""))
        if why: note("-", tid, "skipped", why)
        return why
    build = _run.telemetry.brief_type(base(tid), body) == "build" and bool(opts.get("edit") or not (base(tid).startswith(("plan-", "ask-")) or body.rstrip().endswith("?")))
    return tools.Job(tool, L, prompt, id=tid, cwd=cwd, brief=body, opts=opts, env=env, limit=limit, review=base(tid).startswith("rv"), build=build, skip=skip,
                     diff=lambda: _run.subq_diff(task["cwd"], body, _run.diff_limit(tool)), diff_over=lambda: _run.subq_diff_over(task["cwd"], body, _run.diff_limit(tool)),
                     no_diff=lambda: _run.rv_no_diff(task["cwd"], body), public=lambda: _run.public_brief(cwd, body, opts, tid),
                     framed=lambda text: _run.frames.apply(text, task["frame_name"]), review_rules=_run.REVIEW,
                     review_flag=_run.sr.REQ_FLAG if _run.sr.REQ_FLAG in body else "", swarm=str(_run.tool("swarm")))
def _job_tmp(task):
    d = task.get("_job_tmp")
    if d and os.path.isdir(d): return d
    d = task["_job_tmp"] = tempfile.mkdtemp(prefix="swarm-j-", dir=_clean.TMP or "/tmp"); return d

def _token_cap(tid):
    cap = _config.tuning(pools.R, "job_token_cap")
    if tid.startswith("rv2-") or type(cap) is not int or cap <= 0: return 0
    return cap if not settings.get("tuning.token_cap_arm", pools.R) or prompt.trial_arm(tid, "token-cap") else 0


def _step_tokens(log, offset):
    """Consume complete JSONL events once. Leave an unfinished line for the next poll."""
    try:
        with log.open("rb") as stream:
            stream.seek(offset)
            data = stream.read()
    except OSError: return offset, 0
    end = data.rfind(b"\n") + 1
    try: usage = _tp.oc2_usage(data[:end].decode(errors="replace"))
    except (ValueError, TypeError, AttributeError, OverflowError): usage = None
    return offset + end, sum(usage[k] for k in ("inp", "out", "reason", "cache")) if usage else 0


def _command(lane, task, cwd, brief, limit):
    env = dict(os.environ); public_only = pools.LANES[lane][2]; L = _lane_conf(lane); tool = L["tool"]; kind = tools.of(L); tid = task["id"]
    tmpdir = _job_tmp(task); env.update(TMPDIR=tmpdir, TEMP=tmpdir, TMP=tmpdir)
    try: pools.zdr_guard(L)
    except RuntimeError as e:
        note(lane, tid, "refused", pools.scrub(str(e))[:160]); return None, ("fail zdr_refused", "-", "-")
    if mis := needs.lane_missing(L):
        task["no_retry"] = True; return None, (f"fail missing tool {mis[0]}: {mis[1]}", "-", "-")
    if kind.checkout and not needs.systemd_user_ok():
        task["no_retry"] = True; return None, ("fail " + needs.SYSTEMD_FIX, "-", "-")
    variant = None; base_env = None; tier_plans = pools.tier_plan(L, task) if kind.any_model else []
    brief += _execute.search_hint(L)
    try:
        if kind.any_model:
            task["token_cap"] = _token_cap(tid)
            if public_only: env = _run.clean_env(); env.update(TMPDIR=tmpdir, TEMP=tmpdir, TMP=tmpdir)   # clean_env drops the job tmp; keep it for a public-only host job
            base_env = dict(env)
            model, variant, cmd, env = _opencode_attempt(L, tier_plans[0] if tier_plans else None, env, task, cwd, brief)
        else:
            job = _tool_job(lane, task, cwd, brief, limit, env); cmd, model = kind.command(job), job.model
    except tools.Done as end: return None, (end.state, end.detail, "-")
    _record_model(lane, task, model, variant, L)
    env = _job_env(env, tid); mem = settings.get("limits.job_mem_max", pools.R); unit = None
    if kind.checkout:
        unit = job_unit(lane, task)
        for verb in ("stop", "reset-failed"): subprocess.run(["systemctl", "--user", verb, f"{unit}.scope"], capture_output=True, timeout=120)
    cmd = _wrap_cmd(cmd, tool, unit, mem); log = OUT / f"{tid}.{lane}.log"; _run.keep_box_log(log)
    return dict(env=env, model=model, variant=variant, tool=tool, L=L, cmd=cmd, unit=unit, mem=mem, tier_plans=tier_plans, base_env=base_env, log=log), None
def _run_attempt(lane, task, tree, cwd, brief, spec, limit):
    env, model, variant, tool, L = spec["env"], spec["model"], spec["variant"], spec["tool"], spec["L"]; kind = tools.of(tool)
    cmd, unit, mem, tier_plans, base_env, log = spec["cmd"], spec["unit"], spec["mem"], spec["tier_plans"], spec["base_env"], spec["log"]
    tid = task["id"]; tpath = tree[1] if tree else None; base = tree[3] if tree else None; provider = pools.LANES[lane][1]
    key_leaked = rate_waited = priv_reported = False; attempt = tier_i = 0; text = ""; errs = ""
    cap = task.get("token_cap") if kind.any_model else 0
    offset = used = 0
    while attempt < _run.RATE_ATTEMPTS:
        if cancel_requested(tid): return None, ("cancelled", "-", log.name)
        if pools.STOPPING[0]: return None, ("stopped", "-", log.name)   # no second start while the runner goes down
        start = time.time(); deadline, hard = start + limit, start + _run.HARD_LIMIT
        last_progress, snap, rc = None, _execute.activity(tpath) if tpath else None, None
        last_sz, last_grow, last_cost_sz, cost_cap = -1, start, -1, False
        fe_head0 = task.get("_fe_head0") or (snap.split("\n", 1)[0] if snap else None)
        if snap: task.setdefault("_fe_head0", fe_head0)
        seg_start = len(log.read_text(errors="replace")) if (attempt or tier_i) and log.exists() else 0
        with open(log, "a" if (attempt or tier_i) else "w") as fh:
            p = job_popen(cmd, cwd=cwd, env=env, stdout=fh, start_new_session=not unit and kind.checkout); rs = ResSampler(p.pid); rs.start(); track((p, lane, task, tree))
            while rc is None:
                if cancel_requested(tid): kill_job(p, unit); rc = 124; break
                remaining = deadline - time.time()
                if remaining > 0:
                    try: rc = p.wait(timeout=min(_run.POLL, remaining)); break
                    except subprocess.TimeoutExpired: pass
                now = time.time()
                if tpath and (cur := _execute.activity(tpath)) != snap:
                    snap, last_progress = cur, now
                    if not task.get("_fe_done") and (cur.split("\n", 1)[0] != fe_head0 or any(l.strip() for l in cur.split("\n")[1:])):
                        task["_fe_done"] = True
                        task["first_edit_ts"] = _tp.iso(dt.datetime.fromtimestamp(now, dt.timezone.utc))
                        try: _patch_settings(task["id"], lane, first_edit_ts=task["first_edit_ts"])
                        except Exception as exc: logging.getLogger(__name__).debug("first edit settings write failed: %s", type(exc).__name__)
                try: lsz = log.stat().st_size
                except OSError: lsz = 0
                if lsz != last_sz: last_sz, last_grow = lsz, now
                if cap and lsz != last_cost_sz:
                    offset, delta = _step_tokens(log, offset)
                    used += delta
                    if used >= cap:
                        note(lane, tid, "token_cap", f"{used} >= {cap} tokens")
                        rc = 1; break
                if kind.any_model and _run.stream_error(log, lsz, model, last_grow): rc = 1; break
                if lsz != last_cost_sz and (over := pools.job_over_cap(lane, log)):
                    cost_cap = True; note(lane, tid, "cost_cap", f"${over[0]:.2f} > job_usd ${over[1]:g}"); rc = 1; break
                last_cost_sz = lsz; lim = stall_s(tid, tool, lane)
                if lim and kind.checkout and lsz <= 400 and now - max(last_grow, last_progress or 0) > lim:
                    note(lane, tid, stall_note(lim), f"log {lsz} B"); rc = 124; break
                if now >= deadline:
                    if last_progress is not None and now - last_progress <= _run.PROGRESS_WINDOW and now < hard:
                        deadline = min(hard, now + _run.PROGRESS_WINDOW); note(lane, tid, "extended", f"{int(deadline - start)}s")
                    else: rc = p.poll() if p.poll() is not None else 124
            kill_job(p, unit); p.wait(); reap_job(tid); rs.stop(); note_resources(tid, lane, rs.mem_kb, rs.cpu_s, cwd)
            if rs.oom: note(lane, tid, "oom child", f"{rs.oom} process(es) killed at the {mem} memory cap; the job went on")
            untrack(p); rc = scope_rc(rc, unit)
            if unit: subprocess.run(["systemctl", "--user", "reset-failed", f"{unit}.scope"], capture_output=True)
        raw = log.read_text(errors="replace")
        if (clean := pools.scrub(raw)) != raw: raw = clean; log.write_text(raw)
        text = _tp.oc2_plain(raw)
        if cancel_requested(tid): return None, ("cancelled", "-", log.name)
        if tpath:
            label = "fail key-in-diff" if key_in_tree(tree, pools.key_forms([lane])) else "fail priv-report-in-diff" if priv_report_in_tree(tree) else ""
            if label == "fail priv-report-in-diff" and drop_report(tree, tid, (task.get("opts") or {}).get("output"), start):
                note(lane, tid, "report saved", "dropped from the branch, other commits kept"); label = ""
            if label:
                _execute.reset_tree(tpath, base); note(lane, tid, label, "branch reset to base")
                key_leaked |= label == "fail key-in-diff"; priv_reported |= label == "fail priv-report-in-diff"   # a retry never clears an earlier leak
        if cap and used >= cap:
            task["token_capped"] = True
            reason = f"{used} >= {cap} tokens"
            if key_leaked or priv_reported:
                return None, ("fail key-in-diff" if key_leaked else "fail priv-report-in-diff", reason, log.name)
            if tree:
                try: _execute.save_wip(lane, task, tree, reason, resume=False)
                except _execute.CommitError as e: reason += f" (WIP uncommitted: {str(e)[:160]})"
            return None, ("fail token_cap", reason, log.name)
        errs = tool_errors(text, lane, model)
        if not key_leaked and rc != 0 and (ni := _execute.tier_next(tier_plans, tier_i, errs)):
            tier_i = ni; model, variant, cmd, env = _opencode_attempt(L, tier_plans[tier_i], dict(base_env or {}), task, cwd, brief)
            env = _job_env(env, tid); cmd = _wrap_cmd(cmd, tool, unit, mem); _record_model(lane, task, model, variant, L)
            attempt = 0; note(lane, tid, "tier 429, falling back", model); continue
        tail = text[seg_start:][-1500:]; m = RATE.search(tail) if kind.rate_wait and rc not in (0, 124) else None
        if m:
            rs = reset_s(tail); wait = (rs if rs is not None else 60) + 10
            if wait > 600 or attempt == _run.RATE_ATTEMPTS - 1:
                now = time.time(); key = lane if quota_lane_only(task, L, lane) else provider
                pools.held_at[key] = now; pools.paused[key] = max(pools.paused.get(key, 0), now + wait); pools.hold_causes[key] = "rate"
                (ROOT / "live" / lane).unlink(missing_ok=True)
                try: pools.save_pauses()
                except Exception as exc: logging.getLogger(__name__).debug("save pauses failed: %s", type(exc).__name__)
                note(lane, tid, "rate limit, lane paused", f"{wait}s"); rate_waited = True; break
            note(lane, tid, "rate limit, retrying", f"in {wait}s (try {attempt + 1}/{_run.RATE_ATTEMPTS - 1})"); time.sleep(wait); attempt += 1; continue
        break
    return (text, rc, cost_cap, rate_waited, key_leaked, priv_reported, model, errs), None
def _release_pre_group(task):
    pre = task.pop("pre_group", None) or []
    if pre:
        try: _run.group_release(pre)
        except Exception as exc: logging.getLogger(__name__).debug("pre group release failed: %s", type(exc).__name__)
def run(lane, task):
    """Run one taken brief: worktree/media/sandbox, prompt, offload/session/host gates, command, attempts, closing state."""
    tid = task["id"]; opts = task.get("opts") or {}; cfg = _lane_conf(lane)
    if cancel_requested(tid):
        _release_pre_group(task)
        return "cancelled", "-", "-"
    if _run.disk_low():
        _release_pre_group(task)
        return "held: disk", "-", "-"
    task.setdefault("routing_version", _config.version() or None)
    cwd, tree = _run.worktree(task); task["tree"] = tree; path = tree[1] if tree else None
    task["start"] = git(path, "rev-parse", "HEAD") if tree else None
    shared = task["shared"] = _run.main_worktree(path) if tree else None
    if shared and os.path.realpath(shared) == os.path.realpath(path): task["shared"] = shared = None
    task["shared_head"] = git(shared, "rev-parse", "HEAD") if shared else None
    task["shared_state"] = _run.shared_snapshot(shared) if shared else None; task.pop("host_reason", None)
    if opts.get("media") and (done := media_step(lane, task, tree, cwd)):
        _release_pre_group(task)
        return done
    if (done := _run.sandbox_run(lane, task, tree, cwd)):
        _release_pre_group(task)
        return done
    brief = task["brief"]; kind = _run.telemetry.brief_type(tid, brief); arms = {}
    for slot in _run.frames.conf()["templates"]:
        if slot == "job_tail": continue   # wraps the closing rules, below
        brief, arm = _run.frames.template(tid, slot, brief, lane, kind)
        if arm: arms[slot] = arm
    framed, frame_name, prompt_version = _run.frames.wrap_version(tid, brief, kind, lane, cfg, opts, cwd=cwd)
    task["frame_name"] = frame_name; task["prompt_version"] = prompt_version
    limit = int(opts["timeout"]) if str(opts.get("timeout", "")).isdigit() else cfg["time_limit_s"]
    fixed_tail = job_fixed(pools.LANES[lane][2])
    fixed_tail, arm = _run.frames.template(tid, "job_tail", fixed_tail, lane, kind)
    if arm: arms["job_tail"] = arm
    task["template_arms"] = arms
    brief = job_prompt(framed, cwd, tree, limit, pools.LANES[lane][2], brief, fixed_tail=fixed_tail, output=opts.get("output") or "", kind=kind)
    name = opts.get("session")
    if name: _release_pre_group(task)
    if name and not needs.available(_run.CRSS):
        task["no_retry"] = True; return "fail " + needs.session_missing(_run.CRSS), "-", "-"
    if not name and (done := _run.offload(lane, task, tree, brief, limit)): return done
    task.pop("box_refs", None); task.pop("box_moves", None)
    api_tool = not tools.of(cfg).checkout
    if cfg.get("boxes_only") or (name or not api_tool) and (task.get("box_only") or not _run.host_slot(lane, tid, opts.get("where") == "host", bool(task.get("host_floor")))):
        if tree and git(path, "status", "--porcelain"):
            try: _execute.commit_all(path, task, "WIP: box run failed")
            except _execute.CommitError as e: return "fail commit", str(e)[:160], "-"
        elif tree and git(path, "rev-list", "--count", f"{tree[3]}..HEAD") == "0": _execute.receipt(task, tree, state="held")
        return "held", "-", "-"
    if not api_tool and not _run.host_mem_ok(settings.get("limits.job_mem_max", pools.R)):
        _run.HOST.discard(tid); note(lane, tid, "held", "low memory headroom for the job cap"); return "held", "-", "-"
    if (left := _run.BOX_LEFT.pop(tid, None)):
        brief += f"\nAn earlier run on a remote box already committed its work on this branch; it could not read this host's files. Check those commits and finish what it left: {left}"
    if shared and tree and not (task.get("box_only") or task.get("box_id") or task.get("ssh_only")):
        brief = _run.rewrite_brief_paths(brief, shared, tree[1])
        if o := (task.get("opts") or {}).get("output"):
            absout = os.path.expanduser(o); base = os.path.realpath(shared) + os.sep
            if os.path.isabs(absout) and os.path.realpath(absout).startswith(base):
                task.setdefault("opts", {})["output"] = os.path.join(tree[1], os.path.relpath(os.path.realpath(absout), os.path.realpath(shared)))
    if name:
        task["host_reason"] = "pinned where:host" if opts.get("where") == "host" else "other: crss session"
        write_settings(lane, task, None, None, "local"); return run_session(lane, task, tree, brief, limit, name)
    spec, err = _command(lane, task, cwd, brief, limit)
    if err: return err
    res, early = _run_attempt(lane, task, tree, cwd, brief, spec, limit)
    if early: return early
    text, rc, cost_cap, rate_waited, key_leaked, priv_reported, model, errs = res; tool = tools.of(spec["tool"])
    quota = quota_check(task, lane, text, rc, model)
    outage = rc not in (0, 124) and ("Account authentication is unavailable" in errs or (tool.any_model and bool(OUTAGE.search(errs))))
    state = next((s for s, on in (("fail priv-report-in-diff", priv_reported), ("fail key-in-diff", key_leaked), ("requeued", rate_waited), ("fail cost_cap", cost_cap), ("outage", outage), ("quota", quota)) if on), "ok" if rc == 0 else f"fail rc={rc}")
    if not pools.STOPPING[0] and (reason := tool.failure(rc, text)):
        note(lane, tid, "failure-reason", reason)
    if rc == 0 and (refused := tool.warning(text)): note(lane, tid, f"warning {refused}")
    if rc == 0 and len(text) <= 40: note(lane, tid, "warning tiny output", len(text))
    if re.search("model not found", errs, re.I) or MODEL_NOT_FOUND.search(text or ""): _mark_model_lane(lane, task)
    log_name = spec["log"].name
    if pools.STOPPING[0]: return state, "-", log_name
    if state != "ok" and tree:
        try: _execute.save_wip(lane, task, tree, "timed out, continue", rc)
        except _execute.CommitError as e: return "fail commit", str(e)[:160], log_name
    if pools.STOPPING[0]: return state, "-", log_name
    return state, _execute.receipt(task, tree, lane, state), log_name
def _emit_receipt(lane, task, result, detail, start, end, log, out_dir=None):
    try:
        cfg = _lane_conf(lane); tree = task.get("tree") or (); has_tree = len(tree) > 3
        head = (git(tree[0], "rev-parse", "-q", "--verify", tree[2]) if has_tree else "") or task.get("head_sha") or ""
        files = (git(tree[0], "diff", "--name-only", f"{tree[3]}..{head}") or "").splitlines() if has_tree and head else []
        f = _receipt_facts(lane, task, start, end, out_dir, log); ok = result in ("ok", "reviewed"); job = str(task.get("id", ""))
        diff = ""
        if has_tree and head and len(tree) > 3 and os.path.isdir(str(tree[0])):
            try: diff = _run.git(tree[0], "diff", f"{tree[3]}..{head}") or ""
            except Exception: diff = ""
        final_text = _execute.log_text(log, out_dir, tail=8000)
        kind = _run.telemetry.brief_type(job, task.get("brief") or "")
        try:
            from swarm.hooks import run as run_hooks
            hook_result = run_hooks(job, kind, diff, final_text, task.get("brief") or "")
        except Exception as e:
            hook_result = {"_error": {"status": "error", "error": f"{type(e).__name__}: {e}"[:200]}}
        cause = "" if ok else _causes.classify_error(f"{result} {detail}", rc=1)
        if not ok and str(result).startswith("fail preflight:"): cause = str(result).removeprefix("fail ").split()[0]
        rec = _receipt_mod.Receipt(task=job, attempt=int(task.get("attempt", 1) or 1), lane=str(lane),
            provider=str(cfg.get("provider") or pools.LANES.get(lane, ("", ""))[1] if lane in pools.LANES else ""), model_asked=str(cfg.get("model") or ""),
            model_used=str(task.get("model_eff") or cfg.get("model") or ""), where="box" if task.get("box_only") or task.get("box_id") else "host",
            box_id=str(task.get("box_id") or ""), queued=f["queued"], start=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)),
            end=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end)), rc=0 if ok else 1, result=str(result),
            cause=cause, tokens=f["tokens"], cost_usd=f["cost_usd"], cost_source=f["cost_source"],
            base_sha=str(tree[3]) if has_tree else "", head_sha=str(head), git_repo=str(task.get("git_repo") or ""), files_changed=files, verdict=pools.scrub(str(detail)) if result == "reviewed" else "", mem_kb=f["mem_kb"], cpu_s=f["cpu_s"], frame=str(task.get("frame_name") or task.get("frame") or ""), templates=dict(task.get("template_arms") or {}), hooks=hook_result, preflight=dict(task.get("preflight") or {}))
        _receipt_mod.write_receipt(_receipt_mod.receipt_path(out_dir or OUT, job), rec)
    except Exception as exc: logging.getLogger(__name__).debug("receipt write failed: %s", type(exc).__name__)
def all_lanes_tried(tid, lanes=None):
    """Every lane that can take this job (all lanes when none named) has already tried it."""
    b = base(tid); t = {*tried.get(b, ()), *fast_tried.get(b, ())}
    lanes = set(lanes if lanes is not None else pools.LANES)
    return bool(lanes) and lanes <= t
def _mark_tried(task, lane):
    lanes = tried.setdefault(base(task["id"]), set()); lanes.add(lane); return lanes
def _next_lane(lane, task):
    return _run.retry_lane(pools.R, lane, _mark_tried(task, lane))
def _lane_family(lane):
    """A lane's family: same tool on the same gateway retries its own blind spot, not another's."""
    try:
        L = (pools.R.get("lanes") or {}).get(lane, {})
        return (str(L.get("tool") or lane), str(L.get("gateway") or lane))
    except Exception: return (lane, lane)
def _next_lane_family(lane, skip, fam):
    """Next lane outside every family in fam and outside skip when one exists, else any untried lane:
    strong lanes first, else the next in build order."""
    conf = pools.R; order = _config.build_order(conf)
    rest = [x for x in order if x not in {lane, *skip}]
    cands = [x for x in rest if _lane_family(x) not in fam] or rest
    return _config.pick_retry(conf, lane, order, cands)
def _queue_next(task, lane, state, log, why, nxt):
    if nxt and _run.requeue_once(task, why, nxt): return
    if not nxt: stuck(task, lane, state, log)
    _execute.notify_stuck_owner(task, lane)
def _route_other_lane(lane, task, state, log, start, row_detail, task_detail, why):
    nxt = _next_lane(lane, task); text = why.format(next=nxt or "any")
    _execute.close_job(lane, task, "stopped", row_detail.format(next=nxt or "any"), log, start=start, task_detail=task_detail, before_move=lambda: _queue_next(task, lane, state, log, text, nxt), move_to=DONE)
def _ready(lane, provider):
    go_lane = pools.go_plan_lane(lane)
    if pools.paid_halted(lane):
        if go_lane: pools.go_ok()
        time.sleep(30); return False
    now = time.time()
    gate = ("plan meter" if go_lane and not pools.go_ok() or (_run.plan_used(lane) or 0) >= 98
            else "plan stop" if tools.of(_lane_conf(lane)).plan_stop and not _run.devin_ok(lane) and not _run.box_available() else "")
    if gate: pools.gated[lane] = (gate, now + 45)
    if gate or now < pools.lane_stops.get(lane, 0) or pools.hold_active(lane, now): time.sleep(30); return False
    if now < pools.look_after.get(lane, 0): time.sleep(5); return False
    if (wait := _run.start_due.get(provider, 0) - time.time()) > 0: time.sleep(wait); return False
    return True
def _claim(lane, provider):
    """_claim_scan inside one pools claim pass, shared by the takes it makes (see pools.claim_pass)."""
    with pools.claim_pass():
        return _claim_scan(lane, provider)

def _claim_scan(lane, provider):
    active, cap, lanes, look = pools.active, pools.cap, pools.LANES, pools.look_after
    with _run.start_lock:
        now = t_look = time.time()
        if now < max(look.get(lane, 0), _run.start_due.get(provider, 0)): return None
        with pools.lock:
            if now - _run.stepped[lane] >= _run.STEP and active[lane] >= cap[lane] < lanes[lane][3]:
                cap[lane] += 1; _run.stepped[lane] = now; note(lane, "-", f"cap {cap[lane]}")
            slots = pools.slot_cap(lane); room = active[lane] < slots and sum(active.values()) < _run.TOTAL
        tool = tools.of(_lane_conf(lane)); used_up = tool.plan_stop and not _run.devin_ok(lane)
        hold = bool(_lane_conf(lane).get("boxes_only")) or ((_run.host_hold(lane) or _run.host_full() or _run.draining() == "restart") and tool.checkout) or used_up
        task = _run.take(lane, True) if sum(active.values()) < _run.TOTAL and active[lane] < (slots if pools.pooled(lane) else max(slots, lanes[lane][3])) else None
        sbx, host_wait = bool(task), _run.start_due.get("host", 0) - time.time()
        if not task and room:
            if hold:
                task = _run.box_take(lane)
                if not task and host_wait <= 0 and not _lane_conf(lane).get("boxes_only") and not used_up and _run.host_hold(lane) and _run.host_floor() and not _run.host_full():
                    task = _run.take(lane, floor=True)
                if not task and host_wait <= 0 and not _lane_conf(lane).get("boxes_only") and not used_up and not _run.host_hold(lane) and not _run.host_full():
                    task = _run.take(lane)   # held by a restart drain only: take() gives just what a running job waits for
            elif host_wait <= 0: task = _run.take(lane)
            elif _run.box_guards(lane) or _run.offload_why(lane): task = _run.box_take(lane, _run.SPACING)
        now = time.time()   # taking a brief can take seconds: the spacing and the wait before the next look count from here
        if task:
            boxed = sbx or bool(task.get("box_only")) or bool(_run.offload_why(lane, task))
            if boxed and hasattr(_run, "group_claim"):
                try: pre = _run.group_claim(lane, task)
                except Exception: pre = []
                if pre: task["pre_group"] = pre
            with pools.lock: active[lane] += 1
            _run.start_due[provider] = now + max(_run.SPACING, settings.lane(_lane_conf(lane), "spacing_s"))
            if not boxed: _run.start_due["host"] = now + _run.SPACING
        elif room and not hold and host_wait > 0: look[lane] = now + host_wait
        elif room: look[lane] = now + min(120, max(20, 10 * (now - t_look)))
        return task
def _launch(lane, task):
    _run.reviews.record_reviewed(task)
    try: task["git_repo"] = _paths.git_repo(task.get("cwd") or "")
    except Exception: task["git_repo"] = ""
    start = time.time(); note(lane, task["id"], "start"); _execute.SETTLED.discard(task["id"]); task.pop("_stopped", None); _run._task_open(lane, task); task["t_start"] = start
    try: (ROOT / "live").mkdir(exist_ok=True); (ROOT / "live" / f"{task['id']}.start").write_text(f"{start}\n")
    except OSError: pass
    return start
def _observe(lane, task):
    stop = threading.Event()
    def watch(t=task, l=lane):
        killed, done = False, set()
        while not stop.wait(3):
            if not cancel_requested(t["id"]): continue
            if not killed:
                for p, _l, _t, _tr in live_jobs():
                    if _t is t: kill_job(p, job_unit(l, t))
                killed = True
            if s := _run.SESSIONS.pop(t["id"], None):   # no process or box to kill: the session is the job
                try: _crss("reap", s[3], "--force", capture_output=True)
                except Exception as exc: logging.getLogger(__name__).debug("crss reap failed: %s", type(exc).__name__)
            if (did := (t.get("box_id") or _run.BOXED.get(t["id"]))) and did not in done:
                done.add(did)
                try:
                    if did.startswith("devin-"): _run.sandbox.devin.drs(did, f"pkill -f '[/]tmp/job-{t['id']}-'", 30)
                    else: _run.stop_box(did)
                except Exception as exc: logging.getLogger(__name__).debug("stop box failed: %s", type(exc).__name__)
    threading.Thread(target=watch, daemon=True).start()
    try: return run(lane, task)
    except _execute.CommitError as e: return "fail commit", str(e)[:160], "-"
    except Exception as e: return f"fail {e}", "-", "-"
    finally: stop.set(); _release_pre_group(task); d = task.pop("_job_tmp", ""); d and shutil.rmtree(d, ignore_errors=True)
def _hold_backoff(task):
    tid = task["id"]; n = holds[tid] = holds.get(tid, 0) + 1
    until = task.pop("_box_hold_until", None)
    cooling[tid] = max(cooling.get(tid, 0), until) if until and until > time.time() else time.time() + min(1800, 300 * n)
def _drop_reviews(tid):
    for p in ("rv", "rv2"): (QUEUE / f"{p}-{tid}.md").unlink(missing_ok=True)
def _finish(lane, task, state, got, log, start, slot_release=True):
    provider = pools.LANES[lane][1]; tid = task["id"]; file = task["file"]; queue, done_dir = QUEUE, DONE; cfg = _lane_conf(lane)
    def release(*, look=True, move_to=None):
        if slot_release: _release(lane, task, look=look, move_to=move_to)
        elif move_to is not None: _run.move(file, move_to)
    if cancel_requested(tid):
        _execute.close_job(lane, task, "cancelled", got, log, start=start); release(); return
    ltext = _execute.log_text(log)
    pf_gate = task.get("_preflight_gate") if state == "ok" else None
    if pf_gate:
        check = pf_gate.get("check") or "unknown"
        prompt = pf_gate.get("prompt") or ""
        state = f"fail preflight:{check}"; got = prompt or got
        if pf_gate.get("already"):
            _execute.close_job(lane, task, state, got, log, start=start, duration=True, receipt_detail=got, task_detail=got)
            release(); _drop_reviews(tid); _run.move(file, done_dir); return
        _execute.close_job(lane, task, state, got, log, start=start, duration=True, receipt_detail=got, task_detail=got)
        release(); _drop_reviews(tid)
        why = (prompt + "\n\n" if prompt else "") + f"{pf_gate.get('marker') or 'Pre-flight repair turn already used'} ({check})"
        if _run.requeue_once(task, why): note(lane, tid, "requeued", "preflight repair turn", check)
        else: note(lane, tid, "preflight repair not queued", check)
        _run.move(file, done_dir); return
    box_job = task.get("box_only") or task.get("box_id") or task.get("ssh_only")
    shared_error = "" if box_job else _run.stray_shared_change(task, log)
    if shared_error.startswith("untracked="):
        note(lane, tid, "warning shared-checkout-file", shared_error)
    elif shared_error:
        note(lane, tid, "fail shared-checkout", shared_error)
        if state == "ok":
            state = "fail shared-checkout"; _drop_reviews(_paths.job_of(ROOT, tid))
    if state == "fail blocked":
        task.setdefault("blocked_report", got or "blocked")
        state = "ok"
    if state == "ok" and log != "-" and task.get("tree") and not base(tid).startswith(("rv", "split-")) and not task.get("box_refs") and not task.get("blocked_report"):
        head = task.get("start") or task["tree"][3]
        blocked, line = _run.blocked_report(ltext, task["tree"], head, box=bool(box_job))
        if blocked:
            task["blocked_report"], task["check_tail"] = line[:200], line[:160]
            if blocked == "all":
                _execute.reset_tree(task["tree"][1], head)
                (OUT / f"{tid}.patch").unlink(missing_ok=True)
    if task.pop("token_capped", False):
        _execute.close_job(lane, task, state, got, log, start=start, duration=True)
        _execute.park_brief(file)
        release(); return
    if task.get("kept"):
        why = _run.accept(lane, task, state)
        if why: _drop_reviews(tid)
        _stamp_tests(lane, task)
        _execute.close_job(lane, task, state, got, log, start=start, duration=True, row_state=why or state, task_state=why or state, receipt_result=why or state)
        release(move_to=done_dir); return
    if state == "fail rc=-15":   # outside SIGTERM is a stop, not a failure: WIP-commit, then requeue or continue exactly like on_term
        _execute.stop_job(lane, task, task.get("tree")); release(); return
    try: pools.boost_failure(lane, task.get("model_eff"), state, log)
    except Exception as exc: logging.getLogger(__name__).debug("boost failure record failed: %s", type(exc).__name__)
    if task.pop("parked_cont", None):
        _execute.close_job(lane, task, state, got, log, start=start, row=False, receipt=False, task_state=state); release(look=False); return
    if state == "subq_over":
        release(); why = f"diff {got} B over the limit of {_run.diff_limit(tools.of(cfg))}; {lane} -> any"; _mark_tried(task, lane)
        _execute.close_job(lane, task, state, why, log, start=start, row_state="requeued", task_state=state, task_detail=why, before_move=lambda: _run.to_any(file), move_to=queue); return
    zdr = pools.zdr_lane(cfg) and pools.zdr_refused(log)
    model_refused = not zdr and bool(re.search(r"model not found", tool_errors(ltext, lane, task.get("model_eff")), re.I) or MODEL_NOT_FOUND.search(ltext))
    if zdr or model_refused:
        release()
        if model_refused: _mark_model_lane(lane, task)
        row = "cmd_zdr_no_providers" if zdr else "model not found"
        why = "Command Code returned no zero-retention provider for this model; requeued to {next}." if zdr else f"Lane {lane} answered Model not found; requeued to {{next}}."
        _route_other_lane(lane, task, state, log, start, row + " -> {next}", row, why); return
    pretry = _run.provider_retry(tid, state, cfg.get("tool"), log, lane=lane, model=task.get("model_eff"))
    noop = state == "ok" and _run.build_noop(task, got, log)
    if noop:
        state = "no_work" if _run.no_work_brief(task, got) else "noop"
        if missing := _run.missing_output_detail(task):
            got = f"{got}; {missing}" if got and got != "-" else missing
    elif state == "ok" and got.startswith("no-change") and log != "-" and not task.get("reported_nochange"):   # telemetry takes this answer over its own guess; a phrase match alone is not one
        try: _patch_settings(tid, lane, nochange_ok=1)
        except Exception as exc: logging.getLogger(__name__).debug("nochange settings write failed: %s", type(exc).__name__)
    review = _run.report_review(task, log) if state == "ok" and not pretry and (base(tid).startswith("rv") or task.get("review_verdict")) else None
    if pretry:
        _execute.close_job(lane, task, state, got, log, start=start, row=False, receipt=False, task_state="requeued", task_detail=review or got)
        release(); provider_requeue(lane, task, log); return
    if marker := _run.stray_marker(task, log): note(lane, tid, "warning shared-checkout-commit", marker)
    rv_retry = (state == "ok" and base(tid).startswith("rv") and review is None and log != "-"
                and not tid.endswith(("-retry", "-rq"))
                and not re.search(r"\b(?:commits=[1-9]\d*|branches=[1-9])", got or ""))
    why, _res = _execute.close_job(lane, task, "reviewed" if review else state, review or got, log, start=start, duration=True,
                                   gate=lambda: _run.accept(lane, task, state) if state == "ok" else None, settle=state == "ok" and not tid.startswith("split-"),
                                   row_state="requeued" if rv_retry else None, row_detail="review ended without VERDICT" if rv_retry else None,
                                   receipt_detail=review or got, task_detail=review or got, clean_empty=got)
    _stamp_tests(lane, task)
    release()
    target = _finish_target(lane, task, state, got, log, start, why, review, rv_retry, ltext, shared_error, noop)
    if target is not None: _run.move(file, target)

DROP_VERDICT_LINE = re.compile(r"(?im)^[\s#>_*`-]*(?:final\s+)?(?:decision|verdict)\b[^\n]{0,120}?\bdrop(?:ped|s)?\b")
DROP_VERDICT_BARE = re.compile(r"(?im)^\s*verdict\s*:?\s*\**\s*drop\b")
DROP_PORT_WHERE = re.compile(r"(?i)superseded on main|already landed on main|already on main|already superseded")
DROP_PORT_NONE = re.compile(r"(?i)nothing (?:to |was |is )?port(?:ed|ing)?\b|not ported\b|no code ported\b|nothing ported\b|nothing (?:to|was|is) (?:do|change|land|port)\b")
DROP_SUPERSEDED_MAIN = re.compile(r"(?i)already superseded on main")


def _drop_verdict_hit(text):
    probe = re.sub(r"(?i)\b(?:do not|don't|never|not)\s+drop(?:ped|s)?\b", " ", text)
    verdict = bool(DROP_VERDICT_LINE.search(probe) or DROP_VERDICT_BARE.search(probe))
    closed = not _config.NEGATED_ALREADY_DONE_TEXT.search(text) and bool(
        DROP_SUPERSEDED_MAIN.search(text) or (DROP_PORT_WHERE.search(text) and DROP_PORT_NONE.search(text)))
    return verdict or closed


def report_drop_verdict(task, log):
    """The job's own report ends in a drop verdict: a drop decision/verdict line, superseded or already-on-main with nothing ported, or a bare already-superseded-on-main closeout. Review jobs excluded: their drop verdict is about the reviewed branch."""
    if base(task["id"]).startswith(("rv", "rv2")): return None
    try:
        text = _tp.oc2_plain((OUT / log).read_text(errors="replace"))[-8000:]
    except OSError:
        text = ""
    if not _drop_verdict_hit(text):
        try:   # the committed closeout report of this job's branch, when the log alone does not say it
            cwd = task.get("cwd") or ""
            b = base(task["id"])
            rc, out = _landing_state.git_output(cwd, "show", f"lane/{b}-swarm:REPORT-{b}.md", timeout=30)
            if rc == 0 and out: text = (text + "\n" + out)[-8000:]
        except Exception:
            pass
    if _drop_verdict_hit(text):
        line = next((l.strip().lstrip("#>*-_` ").strip() for l in text.splitlines() if re.search(r"(?i)\bdrop(?:ped)?\b|superseded on main|already (?:landed|on|superseded) main|nothing (?:to |was |is )?port|not ported|no code ported", l)), "")
        return re.sub(r"\s+", " ", line or "superseded on main, nothing to port")[:200] or "report drop verdict"
    return None


def drop_source_branch(task):
    """The branch the land-or-close brief names: the unmerged-code target, else the first lane branch it mentions."""
    brief = task.get("brief") or ""
    try:
        brief += (pathlib.Path(task["file"]).read_text(errors="replace") if task.get("file") else "")
    except OSError:
        pass
    m = re.search(r"(?m)^Land or close unmerged code on (\S+)", brief) or re.search(r"lane/[\w./-]+-swarm", brief)
    if not m: return None
    got = m.group(1) if m.re.groups else m.group(0)
    return got.rstrip(".,;")


def close_drop_report_job(task, lane, log):
    """A no-op job whose report already gave the drop verdict is closed as swarm drop does, recording the source branch, never retried."""
    why = report_drop_verdict(task, log)
    if not why: return False
    tid = task["id"]
    br = drop_source_branch(task)
    script = _paths.tool("swarm", ROOT)
    if not pathlib.Path(script).exists(): script = pathlib.Path(__file__).resolve().parents[3] / "swarm"
    cmd = [sys.executable, str(script), "drop", tid, "--why", why]
    if br: cmd += ["--branch", br]
    moved = None
    try:   # the brief is still in taken/ while _finish_target runs; swarm drop refuses a running job, so step it into done/ for the call and put it back for the caller's move
        src = pathlib.Path(task["file"])
        dst = ROOT / "done" / src.name
        if src.exists() and src.parent.resolve() == (ROOT / "taken").resolve() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True); src.rename(dst); moved = (src, dst)
    except (OSError, KeyError, TypeError):
        moved = None
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), env=dict(os.environ, SWARM_UV_RUN="1", SWARM_ROOT=str(ROOT)), capture_output=True, text=True, timeout=180)
    except Exception as exc:
        logging.getLogger(__name__).debug("drop-verdict close failed: %s", type(exc).__name__); return False
    finally:
        if moved:
            try: moved[1].rename(moved[0])
            except OSError: pass
    if r.returncode != 0:
        logging.getLogger(__name__).warning("drop-verdict close rc=%s %s", r.returncode, (r.stdout + r.stderr)[-200:])
        return False
    note(lane, tid, "dropped", f"report drop verdict closed the job{'; branch ' + br if br else ''}")
    return True


def _finish_target(lane, task, state, got, log, start, why, review, rv_retry, ltext, shared_error, noop):
    provider = pools.LANES[lane][1]; tid = task["id"]; file = task["file"]; queue, done_dir = QUEUE, DONE; cfg = _lane_conf(lane)
    cont_f = queue / f"{_paths.fit_id('', tid, '-cont')}.md"
    target = None
    if why is not None:
        _drop_reviews(tid)
        if _run.gate_requeue(task, why): note(lane, tid, "requeued", why, (task.get("check_tail") or "")[:160])
        target = done_dir
    elif (state == "ok" and base(tid).startswith("rv") and review is None
          and log != "-" and not tid.endswith(("-retry", "-rq"))   # one retry, not a loop: requeue_once and this suffix bound it
          and _run.land_ready.absent_drop(ltext)   # a drop only because that checkout lacked the reviewed branch/commit: no verdict was recorded
          and _run.review_target_present(tid, task.get("cwd", ""), task.get("brief", ""), task.get("opts"))):
        reminder = "Your previous review's checkout lacked the branch/commit it was asked to review, so it recorded no verdict. The target is present in this repo now: review it and end with a final line: VERDICT: land | fix | drop."
        if _run.requeue_once(task, reminder):
            note(lane, tid, "requeued", "review target was absent from that checkout")
        target = done_dir
    elif rv_retry:   # a review that made commits did other work: a retry would repeat it
        reminder = "Your previous review ended without a VERDICT line. End your reply with a final line: VERDICT: land | fix | drop."
        if _run.requeue_once(task, reminder):
            note(lane, tid, "requeued", "review ended without VERDICT")
        target = done_dir
    elif state in ("requeued", "fail rc=-15"): target = _cont_target(task)
    elif state == "outage":
        pools.held_at[provider] = time.time()
        if time.time() >= pools.paused.get(provider, 0):
            b = pools.backoff[provider + "-outage"] = min(1800, pools.backoff.get(provider + "-outage", 150) * 2)
            pools.paused[provider] = time.time() + b; pools.hold_causes[provider] = "outage"
            note(lane, "-", f"{provider} outage, paused {b // 60} min")
        target = _cont_target(task)
    elif state.startswith("held"): _run.give_back(task, lane); _hold_backoff(task)
    elif _run.host_fault(state, log):
        note(lane, tid, "held: disk", "host fault: no space left on device; requeued"); _hold_backoff(task); target = _cont_target(task)
    elif state == "quota":
        if not task.get("conc"):
            pools.cap[lane], _run.stepped[lane] = max(1, pools.cap[lane] // 2) if pools.LANES[lane][3] else 0, time.time()
        _execute.quota_hold(lane, task, task.get("quota_line") or ""); target = _cont_target(task)
    elif state in ("fail rc=-9", "fail rc=137") and tools.of(cfg).checkout:
        if not oom_seen(tid):
            note(lane, tid, "oom", f"killed at the {settings.get('limits.job_mem_max', pools.R)} memory cap; requeued"); target = _cont_target(task)
            if target == QUEUE and _execute.OOM_HINT not in (old := file.read_text()): file.write_text(f"{old.rstrip()}\n{_execute.OOM_HINT}")
        else:
            _mark_tried(task, lane); (queue / f"{_paths.fit_id('', tid, '-cont')}.md").unlink(missing_ok=True); stuck(task, lane, state, log); target = done_dir
    elif noop and close_drop_report_job(task, lane, log):
        target = done_dir
    elif noop:
        b0 = base(tid)
        fast = state == "no_work" and start is not None and time.time() - start < _config.FAST_NOWORK_S \
            and fast_nowork_n.get(b0, 0) < _config.FAST_NOWORK_BOUNCE
        if fast:
            fast_nowork_n[b0] = fast_nowork_n.get(b0, 0) + 1
            fast_tried.setdefault(b0, set()).add(lane)          # remembered, but spends no lane attempt
            skip = {*tried.get(b0, ()), *fast_tried.get(b0, ())}
            fam = {_lane_family(x) for x in fast_tried.get(b0, ())}
            nxt = _next_lane_family(lane, skip, fam)            # next try: a lane of another family
        else:
            nxt = _next_lane(lane, task)
        for q in (cont_f, queue / f"{_paths.fit_id('', base(tid), '-cont')}.md"): q.unlink(missing_ok=True)
        _queue_next(task, lane, state, log, "" if state == "no_work" else _run.NOOP_RETRY_LINE.format(lane=lane), nxt); target = done_dir
    else:
        cont = state != "ok" and cont_f.exists()
        if state == "ok" and got.startswith("no-change"): _run.remember_nochange(task)
        hold_keys = tuple(dict.fromkeys((provider, lane)))
        if state == "ok" and all(start >= pools.held_at.get(k, 0) for k in hold_keys):   # a job started before the last hold says nothing about it
            for k in hold_keys:
                pools.backoff.pop(k, None); pools.backoff.pop(k + "-outage", None); pools.conc_backoff.pop(k, None)
                pools.paused.pop(k, None); pools.hold_causes.pop(k, None)
            try: _run.ops_todo(f"{provider} credit")
            except Exception as exc: logging.getLogger(__name__).debug("ops todo failed: %s", type(exc).__name__)
        elif state != "ok": _run.tried.setdefault(_run.base(task["id"]), set()).add(lane)
        retry = False
        if state == "ok" and tid.startswith("split-"): _run.split_done(task, lane, state, log)
        elif state != "ok" and (task.get("no_retry") or len(_run.tried.get(base(tid), ())) >= _run.MAX_ATTEMPTS or all_lanes_tried(tid)):   # every lane failed it
            if cont: cont_f.unlink(missing_ok=True)
            stuck(task, lane, state, log)
        elif state != "ok" and not cont:
            _run.revise_failed(task, lane, state, shared_error or _retry_error(ltext, lane, task.get("model_eff")))
            retry = True
        target = queue if retry else done_dir
    return target

def worker(lane):
    while not (ROOT / "STOP").exists():
        provider = pools.LANES[lane][1]
        if not _ready(lane, provider): continue
        task = _claim(lane, provider)
        if not task: time.sleep(20); continue
        if _run.disk_low():
            _release_pre_group(task)
            with pools.lock:
                pools.active[lane] -= 1; _run.give_back(task, lane); holds[task["id"]] = holds.get(task["id"], 0) + 1
                cooling[task["id"]] = time.time() + min(1800, 300 * holds[task["id"]]); note(lane, task["id"], "held: disk", "work/ below the free-space floor")
            continue
        start = _launch(lane, task); state, got, log = _observe(lane, task); _run.HOST.discard(task["id"])
        try:
            if pools.STOPPING[0]: return
            _run.BOXED.pop(task["id"], None); _finish(lane, task, state, got, log, start)
        finally: _scrub_files(task["id"])
RATE = re.compile(r"rate.?limit|too many requests", re.I)
OUTAGE = re.compile(r"model_unavailable|model not found|(?:http|status(?:[ _]?code)?|error)\W{0,8}5\d\d\b|(?<![\w=])5\d\d\b|overloaded|Service Unavailable", re.I)
CREDITS = re.compile(r"CREDIT_DEPLETED|(?:HTTP|status(?:[ _]?code)?|error)\W{0,8}402\b|payment required|insufficient[ _](credit|balance)|insufficient (credit|balance|funds)|balance (is )?(empty|exhausted)|credit balance is too low|out of credits|quota exceeded", re.I)
PROVIDER_ERR = re.compile(r"(?:http|status(?:[ _]?code)?|error)\W{0,8}(429|403|5\d\d)\b|(?<![\w=])(429|5\d\d)\b|overloaded|timeout|timed out|connection reset|Endpoint is unavailable|model_call_unavailable|model_reply_empty|Unexpected server error|Upstream request failed|Internal Server Error|\bunavailable\b|\b403\b forbidden", re.I)
RESET = re.compile(r"\b(?:reset )?in (?=\d)(?:(\d+) hours?)?\s*(?:(\d+) min(?:ute)?s?)?\s*(?:(\d+) sec(?:ond)?s?)?", re.I)
RESET_AT = re.compile(r"resets?(?: at)?\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", re.I)
OC_STREAM_ERR = re.compile(r'^timestamp=\S+ level=ERROR[^\n]*message="stream error"', re.I)
QUOTA = re.compile(r"(HTTP|status(?:[ _]?code)?|error)\W{0,8}(429|403|402)\b|payment required|Too Many Requests|too many requests|"
                   r"FreeUsageLimit|GoUsageLimit|rate[ _-]?limit(ed)?\W{0,3}(exceeded|reached|error)|"
                   r"usage limit (has been )?(reached|exceeded)|hit your usage limit|reached (?:your )?(?:[\w-]+ ){0,3}usage limit|usage limit for your plan|quota exceeded|quota has been exhausted|out_of_quota|billing_restricted|"
                   r"refused: subq spend|balance is empty|credit balance is too low|out of credits|insufficient[ _](credit|balance)|insufficient (credit|balance|funds)|balance exhausted", re.I)
CONCURRENCY = re.compile(r"concurrency limit (?:reached|exceeded)|too many concurrent", re.I)
OC_MODEL = re.compile(r"providerID[\"']?\s*[=:]\s*[\"']?([^\s,\"'}]+)[\"']?[\s,]+[\"']?modelID[\"']?\s*[=:]\s*[\"']?([^\s,\"'}]+)", re.I)
FINAL_ERR = re.compile(r"^(?:Error|ERROR|error|Fatal|FATAL|panic)\s*:|^Traceback \(most recent call last\):|^(?P<tool>[a-z][a-z0-9_]*)\s*[:!]")
def _ends_run(line):
    m = FINAL_ERR.match(line.strip())
    return bool(m) and (not m["tool"] or m["tool"] in tools.names())
ANSI = re.compile(r"\x1b\[[0-9;]*m")
BLOCK = re.compile(r"^=== BRIEF[ \t]*\n(.*?)^=== END", re.M | re.S)
PRIV_REPORT_PATH = re.compile(r"(^|/)priv_reports(/|$)")
PROVIDER_RETRIES = "provider_retries.json"
provider_retries, provider_matches, tried = {}, {}, {}
fast_tried, fast_nowork_n = {}, {}   # fast no_work lanes spend no attempt; bounce count bounds the free retries
_retries_root = None
live, SESSIONS = [], {}
holds, cooling = {}, {}
idle_why, skip_by, skip_yields, refuse_why, privacy_told = {}, {}, {}, {}, {}
skip_counts = {"starved_peers": 0, "tried": 0, "cooling": 0, "priv_marker": 0, "non_public": 0, "repo_cap": 0, "overlap": 0, "model_family": 0}
REFUSE_ORDER = ("privacy", "quota", "pinned", "host_only", "after", "repo_cap", "overlap", "kind", "tried", "cooling", "yield", "defer")
skip_line = {"content": None, "at": 0.0}
def reset_s(t):
    rs = [m for m in RESET.finditer(t) if any(m.groups())]
    if rs:
        r = rs[-1]; return int(r[1] or 0) * 3600 + int(r[2] or 0) * 60 + int(r[3] or 0)
    for m in reversed(list(RESET_AT.finditer(t))):
        try: return max(0, int(dt.datetime.fromisoformat(m[1].replace("Z", "+00:00")).timestamp() - time.time()))
        except ValueError: pass
    return None
def base(tid):
    return _paths.CHAIN.sub("", tid)
def base_all(tid):
    return re.sub(r"(?:-r\d+|-cont|-retry|-rq)+$", "", tid)
def round_of(tid):
    t = re.sub(r"(-cont|-retry)+$", "", tid)
    return t if tid.startswith("rv") and t.endswith("-rq") else base(tid)
def git(cwd, *args):
    timeout = WORKTREE_ADD_TIMEOUT if args[:2] == ("worktree", "add") else GIT_TIMEOUT
    rc, out = _landing_state.git_output(cwd, *args, timeout=timeout)
    return out if rc == 0 else None
def note(*cells):
    with pools.lock:
        clean = [pools.scrub(str(c)) for c in cells]
        lane = clean[0] if clean else "-"
        tid = clean[1] if len(clean) > 1 else "-"
        rest = clean[2:]
        status = rest[0] if rest else ""
        detail = rest[1] if len(rest) > 1 else ""
        _run.sr.append(_run.sr.status_file(ROOT), _run.sr.ts_stamp(), tid, lane, status, detail, *rest[2:])
def stuck(task, lane, state, log):
    tid = task["id"]; attempts = tried.get(base(tid), ())
    try: err = " ".join(_tp.oc2_plain((OUT / log).read_text(errors="replace"))[-300:].split())
    except Exception: err = state
    note(lane, tid, "stuck", f"{len(attempts)} attempts", state, *([] if not log or log == "-" else [log]))
    with open(ROOT / "STUCK.md", "a") as fh:
        fh.write(f"- {time.strftime('%m-%d %H:%MZ', time.gmtime())} `{tid}` ({task.get('cwd', '-')}) {len(attempts)} attempts on {sorted(attempts)}; last {lane}: {state}; {err}\n")
def final_process_error(text):
    """The last error block the CLI itself printed, ANSI stripped; '' when the log does not end on one.
    Agent prose after a quoted error is not a process error, so only the error block may follow it."""
    lines = [ln for ln in ANSI.sub("", _tp.oc2_plain(text)).splitlines() if not ln.startswith("box-")]
    while lines and not lines[-1].strip(): lines.pop()
    i = next((j for j in range(len(lines) - 1, -1, -1) if _ends_run(lines[j])), None)
    if i is None: return ""
    trace = lines[i].strip().startswith("Traceback")
    for ln in lines[i + 1:]:
        s = ln.strip()
        if not s or (trace and re.match(r"^[\w.]+(?:Error|Exception|Warning)?\s*:", s)): continue
        if not ln[:1].isspace() and s[0] not in '{["}]},': return ""
    return "\n".join(lines[i:])
def _model_match(m, pid, mid):
    return bool(m) and (not pid or m[1].strip('"\'').lower() == pid) and (not mid or m[2].strip('"\'').lower() == mid)
def provider_error_lines(text, lane, model):
    text = _tp.oc2_plain(text)
    pid, _, mid = str(model or "").partition("/"); pid, mid = pid.lower(), mid.lower()
    out = [ln for ln in (text or "").splitlines() if OC_STREAM_ERR.search(ln) and _model_match(OC_MODEL.search(ln), pid, mid)]
    if fin := final_process_error(text):
        if not tools.of(_lane_conf(lane)).any_model or _model_match(OC_MODEL.search(fin), pid, mid): out.append(fin)
    return out
def _retry_error(text, lane, model):
    if error := final_process_error(text): return error
    if errors := provider_error_lines(text, lane, model): return errors[-1]
    lines = _tp.oc2_plain(text).strip().splitlines()
    if lines and re.match(r"^(?:[\w.]+(?:Error|Exception):|\w+: .+\bline \d+\b)", lines[-1]):
        return lines[-1]
    return ""

def free_limit_line(text, lane, model, rc=0):
    """The provider or CLI error line saying a free usage limit is used up, also the plain last error that names no model; "" otherwise.
    A timed-out run (rc=124) only holds on a provider stream error line that names this lane's model, never a quoted plain error block."""
    fin = final_process_error(text)
    blocks = provider_error_lines(text, lane, model)
    if rc == 124:
        pid0, _, mid0 = str(model or "").partition("/"); pid0, mid0 = pid0.lower(), mid0.lower()
        blocks = [b for b in blocks if OC_STREAM_ERR.search(b) and _model_match(OC_MODEL.search(b), pid0, mid0)]
    elif not OC_MODEL.search(fin): blocks = blocks + [fin]
    for block in blocks:
        if pools.FREE_LIMIT.search(block): return " ".join(block.split())   # one line, keeping a reset named on the next one
    return ""
def tool_errors(text, lane, model):
    text = _tp.oc2_plain(text)
    if not tools.of(_lane_conf(lane)).any_model: return text[-2000:]
    fin = final_process_error(text)
    return "\n".join(provider_error_lines(text[-8192:], lane, model) + ([fin] if fin and not OC_MODEL.search(fin) else []))
def model_tool_run(task, lane=None):
    if task.get("model_eff"): return True
    if (task.get("opts") or {}).get("run"): return False
    return not tools.of(_lane_conf(lane or "")).problem
def quota_lane_only(task, L, lane):
    """A quota-class failure on a paid lane holds that lane only, never a gateway a free sibling shares."""
    return bool(task.get("lane_hold")) or _run.routing.lane_is_paid(L, lane)
def quota_check(task, lane, text, rc, model):
    L = _lane_conf(lane); lines = provider_error_lines(text, lane, model)
    if rc == 124:
        pid0, _, mid0 = str(model or "").partition("/"); pid0, mid0 = pid0.lower(), mid0.lower()
        lines = [ln for ln in lines if OC_STREAM_ERR.search(ln) and _model_match(OC_MODEL.search(ln), pid0, mid0)]
    qline = next((ln for ln in lines if QUOTA.search(ln)), "") or (free_limit_line(text, lane, model, rc) if rc else "")
    conline = next((ln for ln in lines if CONCURRENCY.search(ln)), "")
    errs = tool_errors(text, lane, model)
    if not conline:
        conline = next((ln for ln in errs.splitlines() if CONCURRENCY.search(ln)), "")
    if not qline and not conline:
        qline = next((ln for ln in errs.splitlines() if QUOTA.search(ln) and not pools.FREE_LIMIT.search(ln)), "")
    cline = next((ln for ln in errs.splitlines() if CREDITS.search(ln)), "") if rc else ""
    if pools.FREE_LIMIT.search(cline): qline, cline = qline or cline, ""   # a used-up free allowance is not an empty balance, whatever status it carries
    credit = bool(cline); quota = credit or (rc != 0 and (bool(qline) or bool(conline)))
    lane_only = quota and quota_lane_only(task, L, lane)
    if quota: task["quota_line"] = qline or cline or conline
    if lane_only: task["lane_hold"] = True
    if quota and "pool" in L:
        task["hold"] = pools.pool_hold(L, conline or qline)
        if conline: task["conc"] = True
    if conline and not quota and rc != 0:
        # provider concurrency limit (not a quota/account limit): back off and requeue, never burn an attempt
        quota = True; task["quota_line"] = conline; task["conc"] = True
        if "pool" in L: task["hold"] = pools.pool_hold(L, conline)
        if quota_lane_only(task, L, lane): task["lane_hold"] = True
    if quota and tools.of(L).plan_out(qline):
        if marker := tools.of(L).quota_marker(L, model):
            try: (ROOT / marker).write_text(json.dumps({"at": time.time()}))
            except OSError: pass
    if credit:
        p = L.get("gateway"); key = lane if lane_only else (p or lane)
        pools.held_at[key] = time.time()
        pools.paused[key] = max(pools.paused.get(key, 0), time.time() + 5 * 3600)
        pools.hold_causes[key] = "balance-lane" if lane_only else "credit"
        for f in {lane, key}: (ROOT / "live" / str(f)).unlink(missing_ok=True)
        pools.save_pauses()
    return quota
def _tree_base(tree):
    if not tree or not tree[1] or not tree[3]: return None
    base_ = git(tree[1], "rev-parse", "--verify", "--quiet", f"{tree[3]}^{{commit}}")
    if base_ is None or git(tree[1], "merge-base", "--is-ancestor", base_, "HEAD") is None: return None
    return base_
def key_in_tree(tree, keys):
    keys = [keys] if isinstance(keys, str) else [k for k in keys or () if k]
    base_ = _tree_base(tree) if any(keys) else None
    if base_ is None: return False
    log_, diff = git(tree[1], "log", "-p", f"{base_}..HEAD"), git(tree[1], "diff", base_)
    if any(k in (log_ or "") or k in (diff or "") for k in keys): return True
    for name in (git(tree[1], "ls-files", "--others", "--exclude-standard") or "").splitlines():
        try:
            data = (pathlib.Path(tree[1]) / name).read_bytes()
            if any(k.encode() in data for k in keys): return True
        except OSError: pass
    return False
def _changed_names(tree):
    base_ = _tree_base(tree)
    if base_ is None: return []
    names = [n for n in (git(tree[1], "diff", "--name-only", "--diff-filter=d", "-z", f"{base_}..HEAD") or "").split("\0") if n]   # d: removing a report leaks nothing
    names += [n for n in (git(tree[1], "diff", "--cached", "--name-only", "--diff-filter=d", "-z", base_) or "").split("\0") if n]
    names += [n for n in (git(tree[1], "diff", "--name-only", "--diff-filter=d", "-z", base_) or "").split("\0") if n]
    names += [n for n in (git(tree[1], "ls-files", "--others", "--exclude-standard", "-z") or "").split("\0") if n]
    return names
def priv_report_in_tree(tree):
    return any(PRIV_REPORT_PATH.search(n) for n in _changed_names(tree))
def drop_report(tree, tid, output, start):
    """Save each private report the job wrote, then rewrite base..HEAD without it; False (the caller resets) when that fails."""
    base_, path = _tree_base(tree), pathlib.Path(tree[1])
    def g(*args, env=None):
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, check=True, env={**os.environ, **(env or {})}).stdout
    def s(*args, **kw): return g(*args, **kw).decode(errors="surrogateescape").strip()
    index_file = None
    try:
        history = g("log", "-m", "--no-renames", "--diff-filter=AM", "--format=", "--name-only", "-z", f"{base_}..HEAD").decode(errors="surrogateescape")
        names = sorted({n.lstrip("\n") for n in [*_changed_names(tree), *history.split("\0")] if PRIV_REPORT_PATH.search(n.lstrip("\n"))})
        kept = {n: s("ls-tree", base_, "--", n).split()[:3] for n in names}
        out = pathlib.Path(os.path.expanduser(output or ""))
        for n in names:
            rel = n[PRIV_REPORT_PATH.search(n).start():].lstrip("/")
            named = out.is_absolute() and str(out).endswith("/" + rel)
            src = path / n
            if src.is_file() and not src.is_symlink() and src.resolve().is_relative_to(path.resolve()): data = src.read_bytes()
            elif s("ls-files", "--stage", "--", n): data = g("cat-file", "blob", f":{n}")
            elif (last := s("log", "-1", "--format=%H", "--diff-filter=AM", f"{base_}..HEAD", "--", n)): data = g("cat-file", "blob", f"{last}:{n}")
            else: continue
            dest = out if named else pathlib.Path(_config.site_path("priv_reports")) / (rel.partition("/")[2] or rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            name, i = dest.name, 0
            while True:
                try:
                    with dest.open("xb") as saved: saved.write(data)
                    break
                except FileExistsError:
                    if not dest.is_symlink() and dest.is_file() and dest.read_bytes() == data: break
                    i += 1
                    dest = dest.with_name(f"{tid}-{name}" if i == 1 else f"{tid}-{i}-{name}")
        head, new = s("rev-parse", "HEAD"), {}
        index = {"GIT_INDEX_FILE": s("rev-parse", "--path-format=absolute", "--git-path", "index.drop-report")}
        index_file = pathlib.Path(index["GIT_INDEX_FILE"])
        for c in s("rev-list", "--reverse", "--topo-order", f"{base_}..HEAD").split():
            g("read-tree", c, env=index)
            for n, entry in kept.items():
                if entry: g("update-index", "--add", "--cacheinfo", f"{entry[0]},{entry[2]},{n}", env=index)
                else: g("update-index", "--force-remove", "--", n, env=index)
            made = s("write-tree", env=index); old = s("log", "-1", "--format=%P", c).split(); parents = [new.get(p, p) for p in old]
            if len(old) == 1 and made == s("rev-parse", f"{parents[0]}^{{tree}}"): new[c] = parents[0]; continue
            an, ae, ad, msg = s("log", "-1", "--format=%an%x00%ae%x00%aI%x00%B", c).split("\0", 3)
            new[c] = s("commit-tree", made, *(x for p in parents for x in ("-p", p)), "-m", msg,
                       env={"GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae, "GIT_AUTHOR_DATE": ad})
        g("update-ref", "HEAD", new.get(head, head), head)
        for n, entry in kept.items():
            if entry: g("checkout", "-q", base_, "--", n)
            else:
                g("update-index", "--force-remove", "--", n)
                if (path / n).parent.resolve().is_relative_to(path.resolve()): (path / n).unlink(missing_ok=True)
        return not priv_report_in_tree(tree)
    except (OSError, ValueError, subprocess.CalledProcessError): return False
    finally:
        if index_file: index_file.unlink(missing_ok=True)
def cancel_requested(tid):
    return (ROOT / "live" / f"{tid}.cancel").exists()
def cancel_why(tid):
    try: return (ROOT / "live" / f"{tid}.cancel").read_text(errors="replace").strip()
    except OSError: return ""
def end_cancelled(lane, task):
    f = task["file"]
    if (tree := task.get("tree")) and git(tree[1], "branch", "--show-current") == tree[2]:
        _execute.receipt(task, tree, state="cancelled")
    note(lane, f.stem, "stopped", "cancelled: " + (cancel_why(f.stem) or "by hand"))
    if f.exists(): _run.move(f, DONE)
    (ROOT / "live" / f"{f.stem}.cancel").unlink(missing_ok=True)
@functools.lru_cache(1)
def has_scopes():
    """True when systemd runs this machine; elsewhere (macOS, a container) a job runs without a memory cap, in its own process group."""
    return bool(shutil.which("systemd-run")) and os.path.isdir("/run/systemd/system")
def track(entry):
    with pools.lock: live.append(entry)
def untrack(p):
    with pools.lock: live[:] = [x for x in live if x[0] is not p]   # one step: a job another thread adds meanwhile must not be lost
def live_jobs():
    with pools.lock: return list(live)
def job_unit(lane, task):
    try:
        if not tools.of(pools.R["lanes"].get(lane, {})).checkout: return None
    except Exception as exc: logging.getLogger(__name__).debug("tool lookup failed: %s", type(exc).__name__)
    if not has_scopes(): return None
    return scope_name(task["id"]) if task and task.get("id") else None
def kill_job(p, unit=None):
    if unit:
        try: subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError): pass
    try:
        if not unit and os.getpgid(p.pid) == p.pid: os.killpg(p.pid, signal.SIGKILL)   # its children too: no scope holds them
    except (OSError, TypeError): pass
    try: p.kill()
    except OSError: pass
def job_strays(tid):
    """Processes that carry this job's SWARM_JOB marker in their environment: its children, including ones reparented away from the job (a detached browser), and no other job's."""
    mark, out = f"SWARM_JOB={tid}".encode(), []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == os.getpid(): continue
        try:
            with open(f"/proc/{d}/environ", "rb") as fh: env = fh.read()
        except OSError: continue
        if mark in env.split(b"\0"): out.append(int(d))
    return out
def reap_job(tid):
    for pid in job_strays(tid):
        try: os.kill(pid, signal.SIGKILL)
        except OSError: pass
def stuck_s(now=None):
    if now is None:
        t = time.gmtime(); now = t.tm_hour * 60 + t.tm_min
    for row in itertools.islice(_run.sr.newest_rows(ROOT), 400):   # take() asks this per brief and lane under the start lock: never read the whole ledger here
        if (c := row.raw.split("\t"))[3] in ("ok", "reviewed"):
            ep, md, _ = _run.sr.row_stamp(c)
            if ep is not None: return max(0.0, (time.time() - ep) / 60.0)
            if md is not None: return (now - md) % 1440
    return float("inf")
def plan_used(lane):
    """Percent of the plan used, where the lane's tool can tell; else 0."""
    return tools.of(_lane_conf(lane)).quota(_lane_conf(lane)) or 0
def load_tried():
    for c in _run.sr.status_rows(ROOT, hours=1e9):
        if _config.failed_attempt(c) and c[1] in pools.LANES:
            tried.setdefault(base(c[2]), set()).add(c[1])
        elif _config.fast_nowork_row(c) and c[1] in pools.LANES:
            fast_tried.setdefault(base(c[2]), set()).add(c[1])
def oom_seen(tid):
    return any(len(c) > 3 and c[3] == "oom" and base(c[2]) == base(tid) for c in _run.sr.status_rows(ROOT, hours=1e9))
def _sync_provider_retries():
    """Load the persisted counts for the current ROOT (missing or bad file: keep memory)."""
    global _retries_root
    if _retries_root != ROOT:
        provider_retries.clear(); _retries_root = ROOT
    try: d = json.loads((ROOT / PROVIDER_RETRIES).read_text())
    except (OSError, ValueError): return
    if not isinstance(d, dict): return
    for k, v in d.items():
        try: provider_retries[str(k)] = max(provider_retries.get(str(k), 0), int(v))
        except (TypeError, ValueError): pass
def _save_provider_retries():
    with pools.lock:
        tmp = ROOT / (PROVIDER_RETRIES + ".tmp"); tmp.write_text(json.dumps(provider_retries)); os.replace(tmp, ROOT / PROVIDER_RETRIES)
def provider_retry(tid, state, tool, log_name, lane=None, provider=None, model=None):
    _sync_provider_retries(); b = base(tid)
    if state != "fail rc=1" or not tools.of(tool).retry_errors: return False
    try: text = (OUT / log_name).read_text(errors="replace")
    except OSError: return False
    if lane is None and log_name.endswith(".log"):
        head, sep, tail_lane = log_name[:-4].rpartition(".")
        if sep and tail_lane in pools.R["lanes"]: lane = tail_lane
    if not PROVIDER_ERR.search(tool_errors(text, lane, model or _lane_conf(lane).get("model"))): return False
    if provider is None and lane is not None:
        provider = _lane_conf(lane).get("gateway") or (pools.LANES.get(lane) or (None, None))[1]
    now = time.time(); stopped = False
    if lane is not None:
        with pools.lock:
            ms = [t for t in provider_matches.get(lane, []) if now - t <= 600]; ms.append(now)
            if len(ms) >= 3:
                stopped, ms = True, []
                pools.lane_stops[lane] = max(pools.lane_stops.get(lane, 0), now + 900)
                if provider:
                    pools.held_at[provider] = now
                    pools.paused[provider] = max(pools.paused.get(provider, 0), now + 900); pools.hold_causes[provider] = "provider"
                note(lane, "-", "provider errors: lane stopped 15 min", "3 matches within 10 min")
            provider_matches[lane] = ms
    if provider_retries.get(b, 0) >= 2 and not stopped: return False
    with pools.lock:
        provider_retries[b] = provider_retries.get(b, 0) + 1; _save_provider_retries()
        until = now + (900 if stopped else _run.PROVIDER_RETRY_S)
        cooling[tid] = until; cooling[b] = max(cooling.get(b, 0), until)
        if provider:
            pools.held_at[provider] = now
            pools.paused[provider] = max(pools.paused.get(provider, 0), until); pools.hold_causes[provider] = "provider"
            if lane is not None and pools.pooled(lane): pools.save_pauses()
    return True
def provider_requeue(lane, task, log=None):
    tid = task["id"]; b = base(tid); n = provider_retries.get(b, 0)
    if time.time() < pools.lane_stops.get(lane, 0) and not task.get("no_retry"):
        nxt = _run.retry_lane(pools.R, lane, {*tried.get(b, ()), *fast_tried.get(b, ()), lane}) or "any"
        note(lane, tid, "stopped", f"provider-retry {n}/2 -> {nxt}")
        if not _run.requeue_once(task, f"Provider errors on {lane}; requeued to {nxt}.", nxt): _execute.notify_stuck_owner(task, lane)
        _run.move(task["file"], DONE); return   # requeued, landed, or parked stuck: none of them runs again
    note(lane, tid, "stopped", f"provider-retry {n}/2")
    _run.move(task["file"], DONE if (QUEUE / f"{_paths.fit_id('', tid, '-cont')}.md").exists() else QUEUE)
def stall_s(tid, tool=None, lane=None):
    if own := settings.lane(_lane_conf(lane), "stall_s"): return own
    if tools.of(tool or "").silent: return None   # the time limit bounds it, log silence does not
    return _run.STALL_REVIEW_S if tid.startswith(_run.telemetry.REVIEW_ID_PREFIXES) else _run.STALL_WORK_S
def stall_note(lim):
    return f"stalled-{lim // 60}min-no-output"
def dump_idle_lanes(now=None):
    now = time.time() if now is None else now
    for lane, v in list(pools.LANES.items()):
        gate = v[1]; looking = now < pools.look_after.get(lane, 0); why = ""
        if v[3] and pools.active[lane] < v[3]:
            if pools.paid_halted(lane): why = "paid stop"
            elif (pools.hold_active(lane, now) or now < pools.lane_stops.get(lane, 0)):
                why = "held: " + str(pools.hold_causes.get(lane) or pools.hold_causes.get(gate) or "limit")
            elif now < pools.gated.get(lane, ("", 0))[1]: why = pools.gated[lane][0]
            elif looking and refuse_why.get(lane): why = f"refused every queued brief ({refuse_why[lane]})"   # no reason recorded: the queue was empty
        if not why: idle_why.pop(lane, None)
        elif idle_why.get(lane, ("",))[0] != why: idle_why[lane] = (why, now)
    try: (ROOT / "live" / "idle_lanes.json").write_text(json.dumps({k: dict(why=w, since=int(s)) for k, (w, s) in sorted(idle_why.items())}))
    except OSError: pass
_refusal_throttle = {"at": 0.0}
_refusal_lock = threading.Lock()


def _refusal_log_path():
    return ROOT / "SLOT_REFUSALS.log"


def _rotate_refusal_log(p, max_b=262144, keep=3):
    """Small rotated log: rename .i-1 -> .i up to keep, then the live file to .1."""
    try:
        if p.stat().st_size <= max_b: return
    except OSError: return
    for i in range(keep, 1, -1):
        a = pathlib.Path(str(p) + f".{i - 1}")
        if a.exists():
            try: os.replace(a, pathlib.Path(str(p) + f".{i}"))
            except OSError: pass
    try: os.replace(p, pathlib.Path(str(p) + ".1"))
    except OSError: pass


def record_slot_refusal(now=None):
    """Once a minute at most: why free slots refused the oldest queued brief.

    The oldest queued brief (oldest mtime, settled like take()) is asked of every lane that still has a free slot;
    their refusal reasons and the run/cap lane counts go to a small rotated log so a day of data answers why slots
    sat idle while work waited. Logging only: no state, no behaviour change."""
    now = time.time() if now is None else now
    with _refusal_lock:
        if now - _refusal_throttle["at"] < 60: return False
        _refusal_throttle["at"] = now
    try:
        files = []
        for f in QUEUE.glob("*.md"):
            try: mtime = f.stat().st_mtime
            except FileNotFoundError: continue
            if now - mtime >= 5: files.append((mtime, f))
    except OSError: return False
    if not files: return False
    mtime, oldest = min(files)
    try:
        _text, headers, body = _run._read_brief_entry(oldest)
        cwd, want = headers.get("cwd", ""), headers.get("lane", "any")
        opts = _brief_mod.options(headers)
    except (OSError, ValueError, AttributeError): return False
    rv = oldest.stem.startswith("rv")
    try: tier = _run.tier_of(oldest, text=_text)
    except Exception: tier = 1
    age = now - mtime
    waiting = opts.get("after") and _run.after_block(oldest.stem, opts["after"])
    reasons, free, per = set(), 0, []
    total = sum(pools.active.values())
    for k in sorted(list(pools.LANES)):
        sk = pools.slot_cap(k)
        bound = sk if pools.pooled(k) else max(sk, pools.LANES[k][3] or 0)
        if pools.active.get(k, 0) >= bound or total >= _run.TOTAL: continue
        free += 1
        try: why = "after" if waiting else _run.lane_refuses_brief(k, oldest.stem, want, cwd, body, opts, rv, tier, age)
        except Exception as e: why = f"error: {type(e).__name__}"
        if not why: return False   # a free lane would take the oldest brief now: nothing was refused
        reasons.add(why); per.append(f"{k}:{why}")
    if not free or not reasons: return False
    counts = " ".join(f"{k}={pools.active.get(k, 0)}/{pools.cap.get(k, 0) or pools.LANES[k][3]}" for k in sorted(pools.LANES) if (pools.cap.get(k, 0) or pools.LANES[k][3]))
    line = (f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))} id={oldest.stem} age={int(age)}s want={want}"
            f" refusals={','.join(sorted(reasons))} free={','.join(per)} fleet={total}/{_run.TOTAL} lanes={counts}\n")
    p = _refusal_log_path()
    _rotate_refusal_log(p)
    try:
        with open(p, "a") as fh: fh.write(line)
    except OSError: pass
    return True


def dump_skip_counts(now=None):
    now = time.time() if now is None else now
    with pools.lock:
        any_ = any(skip_counts.values()); parts = []
        if n := skip_counts["starved_peers"]:
            by = " ".join(f"{lane}:[{','.join(sorted(peers))}]" for lane, peers in sorted(skip_by.items()) if peers)
            parts.append(f"starved_peers={n}" + (f" by {by}" if by else ""))
        parts += [f"{k}={v}" for k, v in skip_counts.items() if v and k != "starved_peers"]
        yields = " ".join(f"{lane}={state}" for lane, state in sorted(skip_yields.items()))
        body = ("tick skip-counter " + " ".join(parts) + (" yield " + yields if yields else "")) if any_ else ""
        skip_counts.update(dict.fromkeys(skip_counts, 0)); skip_by.clear(); skip_yields.clear()
    if not any_:
        try:
            if any(QUEUE.glob("*.md")): body = "tick skip-counter none" + (" yield " + yields if yields else "")
        except OSError: body = ""
    if body and (body != skip_line["content"] or now - skip_line["at"] >= 600):
        try:
            with open(ROOT / "OPS_LOOP.log", "a") as fh: fh.write(body + " " + time.strftime("%H:%MZ", time.gmtime(now)) + "\n")
            skip_line.update(content=body, at=now)
        except OSError: pass
