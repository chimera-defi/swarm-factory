"""Operator-host duties and operator ledgers for one swarm host.

The module is deliberately free of legacy flat-module imports. Paths, modules
and side-effectful helpers arrive through the injected ``env`` object (ops_loop
supplies a live view of its compatibility globals), which keeps the duties
testable and keeps ownership of state in the composition layer.
"""
from __future__ import annotations
import logging

import datetime, fcntl, fnmatch, hashlib, importlib, json, os, pathlib, re, sys, tempfile, time, urllib.request

from swarm.addons import bench
from swarm.boxes import hamster
from swarm.core.config import default_branch
from swarm.core.landing.state import read_cache as _read_cache
from swarm.core import config, secrets, settings, telemetry, telemetry_parse as _tp
from swarm.core.brief import parse_headers
from swarm.core.paths import fit_id, id_name

def _conf(env):
    """The loaded config; {} when it is unreadable, which leaves every optional duty off."""
    try: return env.sw.load() or {}
    except SystemExit: return {}


def _quiet(hour, conf):
    """hour (UTC) is inside ops.quiet_hours: from the first up to the last, over midnight when the first is later."""
    a, b = settings.get("ops.quiet_hours", conf)
    return a <= hour < b if a <= b else hour >= a or hour < b


def _hours(conf):
    return "{:02d}-{:02d}Z".format(*settings.get("ops.quiet_hours", conf))


def notify(text, subject="", *, env):
    """Send text with site.notify_cmd; None when none is set, else True when the command succeeded."""
    cmd = settings.get("site.notify_cmd", _conf(env))
    if not cmd: return None
    return env.DRY or env.run(*(c.replace("{subject}", subject).replace("{text}", text) for c in cmd))[0] == 0


# ---- 6 upgrades (daily, quiet hours): host changes, each off until its ops setting is true
def restartable(sessions, version, protect, todo, used_chrome, idle_s):
    """Idle, stale, unprotected sessions; owners of this loop last."""
    ok = [s for s in sessions if s["status"] == "idle" and s["version"] and s["version"] != version and not re.search(protect, s["name"])
          and s["name"] not in todo and not used_chrome(s) and idle_s(s) > 1800]
    return sorted(ok, key=lambda s: s["name"].startswith(tuple(config.site("own_sessions"))))

def transcript(s, *, env):
    return next(env.HOME.glob(f".claude/projects/*/{s['sid']}.jsonl"), None)

def apt_security(*, env):
    """Apply security updates, one log line per package for rollback; docker/containerd restarts wait for a person."""
    if not env.DRY: env.run("sudo", "-n", "apt-get", "update", "-qq")
    sec = [(l.split("/")[0], l.split()[1]) for l in env.run("apt", "list", "--upgradable")[1].splitlines() if "-security" in l]
    pkgs = [n for n, _ in sec if not re.match(r"docker|containerd", n)]
    held = [n for n, _ in sec if n not in pkgs]
    if not pkgs or env.DRY: return f"apt security {len(pkgs)} to apply" + (f", held {' '.join(held)}" if held else "")
    for n, v in sec: env.log_line("apt", f"{n} {env.git_free_version(n)} -> {v}")
    rc, out = env.run("sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=l", "apt-get", "install", "--only-upgrade", "-y", *pkgs, timeout=1200)
    return f"apt security applied {len(pkgs)} rc={rc}" + (f", held {' '.join(held)}" if held else "") + ("" if not rc else f" {out[-200:]}")

def git_free_version(pkg, *, env):
    return env.run("dpkg-query", "-W", "-f=${Version}", pkg)[1]

def reboot(st, sessions, now=None, *, env):
    """Reboot only for a new kernel, announced on the bus a day ahead, in quiet hours, with no busy session and no
    running job. `touch swarm/NO_REBOOT` vetoes."""
    now = now or time.time()
    if not pathlib.Path("/var/run/reboot-required").exists() or "linux-image" not in env.read("/var/run/reboot-required.pkgs"):
        st.pop("reboot_announced", None); st.pop("reboot_log_only", None); return ""
    if (env.ROOT / "NO_REBOOT").exists(): return "; reboot pending, vetoed by NO_REBOOT"
    conf = _conf(env)
    if settings.get("ops.apt_reboot", conf) is not True:   # default off: an unattended kernel reboot is opt-in, never automatic
        if not st.get("reboot_log_only"):
            st["reboot_log_only"] = True
            env.log_line("reboot", "new kernel installed; reboot held (routing ops.apt_reboot is not true)")
        return "; reboot pending, log-only"
    st.pop("reboot_log_only", None)
    if "reboot_announced" not in st:
        if not env.DRY:
            if not (to := config.role("launcher")): return "; reboot pending, site.launcher missing"
            st["reboot_announced"] = now; env.post(st, to, f"ops-loop: new kernel installed. Host reboots in the first idle {_hours(conf)} window after 24 h (no busy session, no swarm job). Veto: touch {env.ROOT}/NO_REBOOT")
        return "; reboot pending, announced"
    busy = [s["name"] for s in sessions if s["status"] == "busy"]
    if now - st["reboot_announced"] < 86400 or not _quiet(time.gmtime(now).tm_hour, conf) or busy or any((env.ROOT / "taken").glob("*.md")):
        return f"; reboot pending ({'busy: ' + ', '.join(busy) if busy else 'waiting for an idle window'})"
    env.log_line("reboot", "idle window: rebooting for the new kernel")
    if not env.DRY:
        st.pop("reboot_announced"); env.put("ops_state.json", json.dumps(st)); env.run("sudo", "-n", "systemctl", "reboot")
    return "; rebooting"

def upgrades(st, *, env):
    """Security updates, session restarts and dependency briefs, once a day in the quiet hours; nothing runs until its ops setting allows it."""
    conf = _conf(env)
    apt, restart, boot = (settings.get(f"ops.{k}", conf) is True for k in ("apt_upgrade", "session_restart", "apt_reboot"))
    if not (apt or restart or boot or settings.get("ops.deps_refresh", conf)): return ""
    day, hour = time.strftime("%F", time.gmtime()), time.gmtime().tm_hour
    sessions, error = [], ""
    if restart or boot:   # both must know which sessions are busy
        rc, js = env.run(env.CRSS, "ls", "--json")
        try:
            if rc: raise ValueError(js)
            sessions = json.loads(js or "[]")
        except ValueError: error = "session list unreadable; restarted nothing"
    pending = "" if error else env.reboot(st, sessions)
    if error and restart: return error
    if (st.get("daily") == day or not _quiet(hour, conf)) and not env.DRY: return f"daily part waits for {_hours(conf)}{pending}"
    out = [error] if error else []
    if env.paused(): out.append("paused (NO_NUDGE): no session restarts, no dependency briefs")
    elif restart:
        line, ok = _restart_stale(sessions, conf, env)
        out.append(line)
        if not ok: return "; ".join(out)
    if apt: out.append(env.apt_security())
    if not env.paused(): out.append(f"deps {env.deps_brief(st)}")
    st["daily"] = day
    return "; ".join(out) + pending


def _restart_stale(sessions, conf, env):
    """(line, done): restart up to three idle sessions that run an older agent version."""
    version, protect = env.run("claude", "--version")[1].split(" ")[0], settings.get("ops.restart_protect", conf)
    if not protect or not re.fullmatch(r"\d+\.\d+\.\d+", version): return "ops.restart_protect unset or agent version unreadable; restarted nothing", False
    f = settings.path("site.todo_file", conf)
    todo = "\n".join(l for l in (env.read(f).splitlines() if f else ()) if l.startswith("- [ ]"))
    def chrome(s):
        t = env.transcript(s)
        return t is None or '"name":"mcp__claude-in-chrome__' in env.read(t)
    stale = env.restartable(sessions, version, protect, todo, chrome, lambda s: time.time() - env.transcript(s).stat().st_mtime)
    done = [s["name"] for s in stale[:3] if env.DRY or env.run(env.CRSS, "restart", s["name"], "--wait-idle", timeout=600)[0] == 0]
    return f"claude {version}: {'would restart' if env.DRY else 'restarted'} {', '.join(done) or 'none'} of {len(stale)} eligible", True


def deps_brief(st, *, env):
    """At most one deps brief a day, for a repo in ops.deps_refresh whose default-branch CI is green, each repo once a week."""
    conf = _conf(env)
    for name in dict.fromkeys(settings.get("ops.deps_refresh", conf)):
        repo = env.WS / name
        lock = next((l for l in ("uv.lock", "package-lock.json") if (repo / l).exists()), None)
        if not lock or time.time() - st.setdefault("deps", {}).get(name, 0) < 7 * 86400: continue
        head = default_branch(repo, pr_only=True).removeprefix("origin/")
        rc, out = env.run("gh", "run", "list", "-b", head, "-L", "1", "--json", "conclusion", cwd=repo)
        if rc or '"success"' not in out: continue
        update, tests = ("uv lock --upgrade", "uv run pytest") if lock == "uv.lock" else ("npm update (lock file only, no new majors)", "npm test")
        landing = (conf.get("landing") or {}).get("tests")
        tests = settings.get("ops.deps_tests", conf) or (landing.get(name) if isinstance(landing, dict) else landing) or tests
        bid = f"deps-{id_name(name)}-{time.strftime('%m%d')}"
        if env.add_brief(bid, f"cwd: {repo}\nlane: any\nDependency refresh: {update}, then {tests}. Commit the lock file only, and only if tests pass as on the base commit.\nLast line: REPORT: sha, packages changed, test result.\n"):
            st["deps"][name] = time.time(); return bid
    return "none due"


LOCKS = {"uv.lock", "package-lock.json"}

def deps_merge(st, *, env):
    """A deps branch of a repo in ops.deps_refresh that touches only lock files becomes a pull request; ops.deps_merge also merges it once its checks pass."""
    run, conf = env.run, _conf(env)
    repos, footer = settings.get("ops.deps_refresh", conf), settings.get("ops.deps_footer", conf)
    out = []
    for name, seen_at in list(st.get("deps", {}).items()):
        if name not in repos: continue
        repo, branch = env.WS / name, f"lane/deps-{id_name(name)}-{time.strftime('%m%d', time.localtime(seen_at))}-swarm"
        files = set(env.git(repo, "diff", "--name-only", f"origin/HEAD...{branch}").split())
        if not files or not files <= env.LOCKS or env.DRY: continue
        state = run("gh", "pr", "view", branch, "--json", "state", "-q", ".state", cwd=repo)[1]
        if state == "MERGED" or state == "CLOSED": continue
        if state != "OPEN":
            env.git(repo, "push", "-q", "-u", "origin", branch)
            body = "Dependency lock refresh by the swarm; merged only when checks pass." + (f"\n\n{footer}" if footer else "")
            rc, text = run("gh", "pr", "create", "--head", branch, "--title", f"deps: refresh {name} lock", "--body", body, cwd=repo)
            out.append(f"{name} PR {'opened' if not rc else 'failed: ' + text[-80:]}")
        elif settings.get("ops.deps_merge", conf) is True and run("gh", "pr", "checks", branch, cwd=repo)[0] == 0:
            rc, text = run("gh", "pr", "merge", branch, "--merge", "--body", "Tested: gh pr checks pass", cwd=repo)
            out.append(f"{name} deps {'merged' if not rc else 'merge failed: ' + text[-80:]}")
    return ", ".join(out)


# ---- self-improve (one checks table, wake on red)
def repeats(*, env):
    """(rule number, rule, status, check) rows of the operator-repeats ledger."""
    path = config.site_path("repeats")
    for line in env.read(path).splitlines() if path else ():
        c = [x.strip() for x in line.split("|")]
        if len(c) >= 12 and c[1].isdigit(): yield c[1], c[2], c[9], c[8]

def self_improve(st, *, env):
    """Count rules that recurred after their fix, and queue one brief that turns one of them into a DUE.tsv check."""
    return env.model_loop(st, "self_improve", lambda: env._self_improve(st)) or ""


def _auto_brief_off(kind, *, env):
    """True unless tick.self_fix lets the swarm write briefs against its own code (selfcheck, fixf); tick.auto_briefs_off or the environment then switches single kinds off."""
    off = (os.environ.get("SWARM_AUTO_BRIEFS_OFF") or "").strip().lower()
    if off in ("1", "true", "all") or kind in {x.strip() for x in off.split(",") if x.strip()}:
        return True
    try: conf = env.routing.load()
    except (Exception, SystemExit): return True
    if settings.get("tick.self_fix", conf) is not True: return True
    val = (conf.get("tick") or {}).get("auto_briefs_off")
    if val is True or val == "all":
        return True
    if isinstance(val, (list, tuple, set)):
        return "all" in val or kind in val
    return False


def _selfcheck_tried(value, day):
    if not value: return False
    if value == "landed": return True
    try: return (datetime.date.fromisoformat(day) - datetime.date.fromisoformat(str(value))).days < 7
    except (TypeError, ValueError): return True


def _self_improve(st, *, env):
    ROOT = env.ROOT
    if env._auto_brief_off("selfcheck"):
        return "selfcheck auto-briefs off"
    day = time.strftime("%F", time.gmtime())
    rows = list(env.repeats())
    recurred = [r for r in rows if r[2].startswith("RECURRED")]
    hist = st.setdefault("manual", {}); hist[day] = len(recurred)
    for d in sorted(hist)[:-60]: hist.pop(d)
    week = hist[sorted(hist)[-8:][0]]
    out = f"recurred rules {len(recurred)} (was {week} up to 7 d ago)"
    for b in (l for l in env.read(env.landed_file(ROOT)).split() if l.startswith("lane/selfcheck-")):
        st.setdefault("tried", {})[b.split("-")[1]] = "landed"
    ready = [r.split("\t")[1] for r in env.read(env.land_ready_file(ROOT)).splitlines() if "lane/selfcheck-" in r and "\tREADY" in r]; coord = config.role("coordinator")
    if ready and coord: env.post(st, coord, f"ops-loop: new check ready, review the one DUE.tsv line and merge: {', '.join(ready)}")
    tried = st.get("tried", {})
    pick = next((r for r in sorted(recurred, key=lambda r: r[3] not in ("-", "")) if not _selfcheck_tried(tried.get(r[0]), day)), None)
    if ready or not pick or not coord or any(any((ROOT / d).glob("selfcheck-*.md")) for d in ("queue", "taken")):
        return out + (f"; waiting on merge of {ready[0]}" if ready else "; no new check queued") + ("" if coord else "; coordinator missing (site.coordinator)")
    name = f"selfcheck-{pick[0]}-{time.strftime('%m%d')}"
    text = (f"cwd: {ROOT}\nlane: any\nThe operator keeps having to repeat this rule: {pick[1][:500]}\nAdd exactly one row to DUE.tsv (tab separated: *, "
            f"{coord}, rule-{pick[0]}, shell check) whose check prints one line only while the rule is visibly broken on this host and nothing "
            "otherwise (read-only, under 30 s). Run it, show its output, change nothing else. If no honest check exists, commit nothing and say why.\n" + env.QUALITY)
    if env.add_brief(name, text):
        st.setdefault("tried", {})[pick[0]] = day; out += f"; queued {name}"
    return out


# ---- ASKS 1252 speed trials (the 100x method on one owned project at a time)
def speed_trial(st, *, env):
    """Queue the recurring 100x speed trial on the converging model loop; it starts daily and resets to daily on a landed find."""
    try: start = list(env.LOOP_STEPS_H).index(24)
    except (AttributeError, ValueError): start = 0
    return env.model_loop(st, "speed_trial", lambda: env._speed_trial(st), start_step=start, outcome_fn=env._speed_outcome) or ""


def _speed_repos(*, env):
    """Existing checkouts of the repos site.owners owns, workspace-relative unless the entry is absolute; never repos.unowned."""
    conf = _conf(env)
    owners = (conf.get("site") or {}).get("owners") or {}
    names = sorted({str(x).strip() for xs in owners.values()
                    for x in ([xs] if isinstance(xs, (str, os.PathLike)) else (xs or [])) if str(x).strip()})
    base = pathlib.Path(os.path.expanduser(str((conf.get("repos") or {}).get("workspace") or getattr(env, "WS", ""))))
    skip = config.unowned(conf)
    skip_real = {os.path.realpath(os.path.expanduser(str(s))) for s in skip if os.path.isabs(os.path.expanduser(str(s)))}
    out, seen = [], set()
    for name in names:
        raw = os.path.expanduser(name)
        p = pathlib.Path(raw) if os.path.isabs(raw) else base / name
        key = os.path.realpath(p)
        if p.is_dir() and key not in seen and name not in skip and p.name not in skip and key not in skip_real:
            seen.add(key); out.append(p)
    return out


SPEED_RESULT = re.compile(r"SPEED_TRIAL:\s*(?:find|empty)\s+pct=?\s*(\d+(?:\.\d+)?)\s*%?", re.I)


def _speed_pct(root, ids):
    """Best measured gain a finished speed brief wrote into its patch's report, else None."""
    best = None
    for bid in ids or []:
        try:
            with open(pathlib.Path(root) / "out" / f"{bid}.patch", errors="replace") as f:
                for line in f:
                    for m in SPEED_RESULT.finditer(line):
                        best = max(float(m[1]), best or 0.0)
        except OSError: continue
    return best


def _speed_outcome(st, ids, now=None, *, env):
    """The generic loop outcome, except a measured gain under 5% is empty even when its report-only branch is still pending or landed,
    and a dropped report-only branch whose non-report fix landed on the repo main counts as a find."""
    outcome, detail = env.loop_outcome(st, ids, now)
    pct = _speed_pct(env.ROOT, ids)
    if pct is not None and pct < 5 and outcome != "error": return "empty", detail
    if outcome == "empty" and pct is not None and pct >= 5:
        from swarm.core.queue import landed_fix_on_main
        for bid in ids or []:
            if landed_fix_on_main(env.ROOT, bid): return "find", bid
    return outcome, detail


def _speed_trial(st, *, env):
    if any(any((env.ROOT / d).glob("speed-*.md")) for d in ("queue", "taken")): return "speed trial already queued"
    repos = _speed_repos(env=env)
    if not repos: return "no owned project checkouts"
    rec = st.setdefault("model_loops", {}).setdefault("speed_trial", {})
    i = int(rec.get("next_repo", 0) or 0) % len(repos)
    repo = repos[i]
    slug = re.sub(r"[^a-z0-9]+", "-", repo.name.lower()).strip("-") or "project"
    bid = fit_id("speed-", f"{slug}-{time.strftime('%m%d%H%M', time.gmtime())}")
    text = (f"cwd: {repo}\nlane: any\nby: ops-speed-trial\ncampaign: ASKS 1252\n\n"
            "Trial this method on this repo, as the operator asked (X, 12-13): \"Massively improve this project. Target a 100x speedup and 99.9% reductions in CPU, RAM, storage, and bandwidth usage. Study real workloads. Implement improvements I'd never think to ask for. Benchmark before and after, prevent regressions, and iterate until gains are marginal.\"\n\n"
            "Work on your branch. Find the code that runs most often in real use, measure it, improve it, keep behaviour and tests. A real find is an honest before/after gain of at least 5% in wall time, CPU, RAM, storage, bandwidth or tokens. Commit each real find with its before/after numbers. If the best measured gain is under 5%, commit nothing and end the report with `SPEED_TRIAL: empty pct=<best>`; otherwise end with `SPEED_TRIAL: find pct=<measured>` (pct is the positive percent improvement: 8.8 for an 8.8% cut).\n"
            f"Report at most 20 lines in REPORT-{bid}.md: each change with measured before/after (command, n), tests run, and the SPEED_TRIAL line.\n" + getattr(env, "QUALITY", ""))
    if env.add_brief(bid, text):
        rec["next_repo"] = (i + 1) % len(repos)
        return f"queued {bid} on {repo.name}"
    return "speed trial brief refused"


# ---- 7 remember to do
def todo(key, text=None, *, env):
    """Add one unchecked line naming key to site.todo_file, under its heading, or (text None) remove it because its check passes again."""
    f = settings.path("site.todo_file", _conf(env))
    if f is None: return "" if text is None else "no site.todo_file"
    lines, heading = env.read(f).splitlines(keepends=True), settings.get("site.todo_heading", _conf(env))
    mine = [l for l in lines if l.startswith("- [ ]") and key.lower() in l.lower()]
    if text is None:
        if not mine: return ""
        new = [l for l in lines if l not in mine]; what = f"removed from {f.name}"
    else:
        if mine: return f"already on {f.name}"
        at = next((i for i, l in enumerate(lines) if l.startswith("#") and heading in l), None)
        if at is None: return f"no heading {heading!r} in {f.name}"
        new = lines[:at + 1] + [f"- [ ] {text}\n"] + lines[at + 1:]; what = f"added to {f.name}"
    if not env.DRY: f.write_text("".join(new))
    return what


def credit_todo_clear(st=None, now=None, *, env):
    """Drop the top-up row of a paid lane once its credit hold has lifted; '' while any such hold stands."""
    now = time.time() if now is None else now
    pz = env.jload(env.ROOT / "pauses.json", {})
    holds = pz.get("holds", {})
    gone = []
    for lane, v in (env.sw.load() or {}).get("lanes", {}).items():   # a hold stands under the lane or, when its whole provider is out, the gateway
        if env.routing.lane_held(holds, lane, v, now): continue   # the cause entry leaves pauses.json with the expired hold, so a resumed lane is judged by holds alone
        if env.routing.lane_is_paid(v, lane) and v.get("gateway") and env.todo(f"{v['gateway']} credit"): gone.append(v["gateway"])
    return f"removed credit rows: {', '.join(sorted(set(gone)))}" if gone else ""


def _append_ask(f, body, text):
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)   # held until close, which also flushes: an earlier unlock let two rows take one id
        fh.seek(0); body = fh.read()
        ids = {line.strip().strip("|").split("|", 1)[0].strip() for line in body.splitlines() if line.startswith("|")}
        rid = max((int(n) for n in re.findall(r"^\| *(\d+)", body, re.M)), default=0) + 1
        while str(rid) in ids: rid += 1
        fh.seek(0, os.SEEK_END)
        who = config.role('coordinator') or '-'
        fh.write(("" if body.endswith("\n") or not body else "\n") + f"| {rid} | {time.strftime('%m-%d %H:%MZ', time.gmtime())} | {text} | {who} | us | OPEN: see swarm/OPS_LOOP.log | {who} | RECEIPT owed: see swarm/OPS_LOOP.log |\n")


def _due_ask(st, key, *, env):
    """One log line, and one row in site.asks_file, a day for a DUE.tsv key outside ops.due_duties (the check is skipped, never run)."""
    day = time.strftime("%F", time.gmtime())
    seen = st.setdefault("due_skipped", {})
    if seen.get(key) == day or env.DRY: return
    seen[key] = day
    env.log_line("due", f"{key}: skipped, not in ops.due_duties")
    if f := settings.path("site.asks_file", _conf(env)):
        _append_ask(f, env.read(f), f"DUE.tsv row {key} is not in ops.due_duties; review its command, then add the key there or remove the row")


def due(st, now=None, *, env):
    """DUE.tsv: when (ISO UTC, fires once; * = checked every run) / who / key / shell check.
    Output means act; silence with rc 0 means fine (an operator line is then removed); rc != 0 is a broken check.
    Only keys in ops.due_duties run: a drafted row stays inert until a person has read its command and added its key, so a bad draft
    cannot run shell. A * entry is told once a day. In ops.due_hourly it wakes its session instead, at most hourly, and while the finding
    stands the gap doubles (1, 2, 4 ... 24 h); a clean check after the gap starts over. The bus row is only for a wake that failed: it woke the session twice."""
    now = now or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    conf = _conf(env); allowed, hourly = settings.get("ops.due_duties", conf), settings.get("ops.due_hourly", conf)
    fired, asked, needs, out = st.setdefault("due", {}), st.setdefault("asked", {}), [], []
    gaps = st.setdefault("due_gap", {})   # key -> [quiet until, hours]
    for line in env.read(env.ROOT / "DUE.tsv").splitlines():
        if not line.strip() or line.startswith("#"): continue
        when, who, key, cmd = line.split("\t", 3)
        row = f"{who}|{key}"
        if env.DRY or (when != "*" and (now < when or fired.get(row, fired.get(key)) == when)): continue
        if key not in allowed:
            env._due_ask(st, key); continue
        rc, text = env.run("bash", "-c", cmd, cwd=env.ROOT)
        if rc: env.flag(st, f"DUE {key}: check failed rc={rc} {text[-120:]}"); continue
        if when != "*": fired[row] = when
        if who == "operator":
            if not text:
                asked.pop(key, None)
                if done := env.todo(key): out.append(f"{key}: {done}")
                continue
            needs.append(text)
            if key not in asked:   # once per episode: a ticked line is not re-added until the check has passed again
                asked[key] = now; out.append(f"{key}: {env.todo(key, text)}: {text}")
        elif key in hourly and when == "*" and now < gaps.get(row, gaps.get(key, [""]))[0]: continue   # told, and still inside its gap
        elif not text: gaps.pop(row, None); gaps.pop(key, None)
        elif fired.get(row, fired.get(key)) != ((slot := now[:13 if key in hourly else 10]) if when == "*" else None):
            if when == "*": fired[row] = slot
            idle_dup = key in hourly and bool(re.search(r"no starts in last 12 ?h", text or "")) and not re.search(r"(?i)not updated|missing|disabled|is not active|unreadable|\brc=|stuck|fix first|operator:|\bfail|\bdisk\b", text or "")   # the queue condition alone: the queue-low wake already tells it once
            woke = key in hourly and not idle_dup and env.wake(who, f"ops-loop due {key}: {text}"[:900], no_bus_mirror=True)
            if woke and when == "*":
                g = gaps.get(row) or gaps.get(key)
                h = min(24, 2 * g[1]) if g else 1
                gaps[row] = [(datetime.datetime.strptime(now, "%Y-%m-%dT%H:%MZ") + datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%MZ"), h]
            if who != "-" and not woke and not idle_dup: env.post(st, who, f"ops-loop due {key}: {text}")
            out.append(f"{key}: {text[:200]}")
    st["needs"] = needs
    return "; ".join(out) or f"nothing new; {len(needs)} waiting on operator"


def loop_line(st, *, env):
    """Digest line: model/sweep loops by step, plus which find reset which loop."""
    loops = st.get("loops") or {}
    if not loops: return ""
    by, finds = {}, []
    for key, rec in loops.items():
        step = env.LOOP_STEPS_H[min(max(int(rec.get("step", env.LOOP_START)), 0), len(env.LOOP_STEPS_H) - 1)]
        label = key.removeprefix("model:").removeprefix("sweep:")
        by.setdefault(step, []).append(label)
        if rec.get("outcome") == "find" and rec.get("reset_by"):
            finds.append(f"{label}<-{rec['reset_by']}")
    bits = [f"{h}h {len(by[h])}:{','.join(by[h][:3])}{'+' if len(by[h]) > 3 else ''}" for h in env.LOOP_STEPS_H if h in by]
    return "loops " + "; ".join(bits) + ("; reset " + ", ".join(finds[:6]) if finds else "")


def atomic_put(name, text, *, env):
    """Write ROOT/name atomically (a menu reader never sees half a file); --dry writes nothing."""
    if env.DRY: return
    p = env.ROOT / name
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


def pulse_summary(d, *, env):
    """One sentence of queue, capacity and 24h success from pulse.collect's data."""
    rows = [r for x in (d.get("lane_table") or {}).values() if (r := x.get("h24"))]
    jobs, ok = sum(r.get("jobs") or 0 for r in rows), sum(r.get("ok_n") or 0 for r in rows)
    success = f"{100.0 * ok / jobs:.0f}%" if jobs else "-"
    return (f"queue {sum(d.get('queue', {}).values())}; run/cap {sum(d.get('run', {}).values())}/{sum(d.get('cap', {}).values())}; "
            f"24h {jobs} jobs, {success} success")


def pulse_artifact(now=None, *, env):
    """(collect data, raw pulse, Markdown artifact). The artifact is the menu pulse: data only, zero model tokens."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if env.DRY:
        d = {"now": now.strftime("%Y-%m-%d %H:%MZ"), "queue": {}, "run": {}, "cap": {}, "lane_table": {}}
        body = "(dry: pulse not collected)"
    else:
        d = env.pulse.collect(root=env.ROOT, cfg=env.sw.load(), now=now, dry=env.DRY)
        body = env.pulse.render(d)
    text = f"# Swarm pulse {d['now']}\nAnswer: {env.pulse_summary(d)}. Refreshed by the swarm tick; zero model tokens.\n\n```text\n{body}\n```\n"
    return d, body, text


def write_pulse(now=None, st=None, *, env):
    """Refresh PULSE.md and return its text. st, the tick state, keeps the done-not-landed answer between git reads."""
    d, _body, text = env.pulse_artifact(now)
    if st is not None and d.get("done_unlanded"): st["done_unlanded"] = d["done_unlanded"]
    env.atomic_put("PULSE.md", text)
    return text


def daily_digest_text(now, cost, d, body, loops="", *, env):
    """The dated operator-facing digest. Cost is a data section here, never a separate message."""
    cost = cost or "cost unavailable"
    waste = env.waste_line(now) if hasattr(env, "waste_line") else ""
    return (f"# Swarm daily digest {now:%Y-%m-%d}\n"
            f"Answer: {env.pulse_summary(d)}. Cost is below; zero model tokens.\n\n"
            f"Generated {d['now']} from {env.digest_sources}.\n\n"
            f"## Cost\n{cost}\n\n## Waste\n{waste or 'waste unavailable'}\n\n## Land rate\n{env.land_rate_line()}\n\n"
            + (f"## Loops\n{loops}\n\n" if loops else "")
            + f"## Swarm pulse\n```text\n{body}\n```\n")


def write_daily_digest(now=None, loops="", *, env):
    """Write DIGEST.md, its dated copy and a fresh PULSE.md; return the digest. No message and no model tokens."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    d, body, pulse_text = env.pulse_artifact(now)
    env.atomic_put("PULSE.md", pulse_text)
    text = env.daily_digest_text(now, env.cost_line(now.strftime("%Y-%m-%d")), d, body, loops)
    env.atomic_put("DIGEST.md", text)
    env.atomic_put(f"reports/DIGEST_{now:%Y-%m-%d}.md", text)
    return text


def pulse_snapshot(st, *, env):
    """Keep the menu's pulse artifact current on every tick; healthy refreshes stay out of OPS_LOOP.log.
    Also refresh the daily scorecard TSV from telemetry state (same tick, no model tokens)."""
    with _read_cache():
        env.write_pulse(st=st)
    if not env.DRY:
        try:
            env.reports.save_daily(root=env.ROOT)
        except Exception as exc: logging.getLogger(__name__).debug("daily scorecard refresh failed: %s", type(exc).__name__)
    return "dry: would refresh PULSE.md" if env.DRY else ""





def lane_bench(st, now=None, *, env):
    """Once per UTC day, on the first tick: rewrite out/LANE_BENCH.md, LANE_BENCH.tsv and TOKEN_STUDY.md from telemetry (windowed lane_day rows, the study text); no model calls."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    day = f"{now:%F}"
    if st.get("lane_bench") == day: return ""
    if env.DRY: return "dry: would refresh out/LANE_BENCH.md, LANE_BENCH.tsv and TOKEN_STUDY.md"
    tm, out = env.tele(), env.ROOT / "out"
    bench.bench_write(tm, out); bench.study_write(tm, out)
    st["lane_bench"] = day
    return f"lane bench refreshed for {day}: out/LANE_BENCH.md, LANE_BENCH.tsv, TOKEN_STUDY.md"


def digest(st, now=None, *, env):
    """Keep DIGEST.md current; at ops.digest_hour send only the items that need a person, never cost or stat lines."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    day = f"{now:%F}"
    at = settings.get("ops.digest_hour", _conf(env))
    missing = not (env.ROOT / "DIGEST.md").exists()
    file_due = missing or (now.hour >= at and st.get("digest_file") != day)
    alert_due = now.hour == at and st.get("digest") != day
    if not file_due and not alert_due: return "not due"
    loops = env.loop_line(st)
    if loops: env.write_daily_digest(now, loops=loops)
    else: env.write_daily_digest(now)
    needs = st.get("needs") or []
    sent = 0
    if needs and alert_due:
        msg = f"Needs you ({len(needs)}): " + " | ".join(needs)[:600]
        ok = notify(msg, "swarm digest", env=env)
        if ok is False: env.flag(st, "daily digest: site.notify_cmd failed"); return "digest written; send failed"
        sent = len(needs) if ok else 0
        st["digest"] = day
    if file_due: st["digest_file"] = day
    return "wrote digest" + (f"; sent {sent} operator alert(s)" if sent else "; no operator alert")


def _ask_repeat(f, duty, detail, *, env):
    """Update in place the one open row of site.asks_file for the same duty failure with the same message filed within 6h; True when done."""
    now = time.time()
    hit = ""
    for line in env.read(f).splitlines():
        c = line.split("|")
        if len(c) < 9 or not c[6].strip().startswith("OPEN"): continue
        m = re.match(r"\s*ops_loop duty failed: (\S+) (\S+): (.*?)\s*$", c[3] or "")
        if not m or m[1] != duty or (m[3] or "").strip() != detail: continue
        ep = env.sr.ts_epoch(c[2].strip())
        if ep is None or ep > now + 60 or now - ep > 6 * 3600: continue
        hit = c[1].strip(); break
    if not hit: return False
    def bump(l):
        c = l.split("|")
        if len(c) < 9: return l
        c[2] = f" {time.strftime('%m-%d %H:%MZ', time.gmtime())} "
        c[6] = c[6].rstrip() + " repeat"
        return "|".join(c)
    return env.edit_ledger(f, hit, bump)


def ask_row(st, duty, err, *, env):
    """Self-heal: one row of site.asks_file per failure key (duty + error type) per day, owned by the coordinator; guard_duty decides the day.
    A second failure of the same duty with the same message within 6h updates that row instead of adding one."""
    if env.DRY: return
    f = settings.path("site.asks_file", _conf(env))
    key = f"{time.strftime('%F')} {duty} {type(err).__name__}".replace("|", "/").replace("\n", " ")
    detail = str(err)[:120].replace("|", "/").replace("\n", " ")
    failed = st.setdefault("failed", [])
    if key in failed:
        if f: env._ask_repeat(f, duty, detail)
        return
    if f and not env._ask_repeat(f, duty, detail):
        _append_ask(f, env.read(f), f"ops_loop duty failed: {key[11:]}: {detail}")
    env.fb.fb_file(f"ops_loop duty {duty} failed: {str(err)[:200]}", "bug", "swarm-ops", root=env.ROOT)
    st["failed"] = (failed + [key])[-100:]


def reload_touched(e, *, env):
    """importlib.reload of the modules a race failure touched: a merge or restart that landed between the import and the
    call left names on disk that the running modules do not have yet, so one reload picks them up before one retry."""
    ops_module_name = getattr(env, "ops_module_name", "swarm.ops_loop")
    names = set(re.findall(r"from '([^']+)'", str(e))) | set(re.findall(r"No module named '([^']+)'", str(e)))
    names |= set(re.findall(r"module '([^']+)' has no attribute", str(e)))
    tb = e.__traceback__
    files = set()
    while tb:
        files.add(os.path.realpath(tb.tb_frame.f_code.co_filename)); tb = tb.tb_next
    for n, m in list(sys.modules.items()):
        f = getattr(m, "__file__", None)
        if f and os.path.realpath(f) in files: names.add(n)
    skip = {"__main__", __name__, ops_module_name, "pytest", "_pytest"}
    skip |= {n for n in list(sys.modules) if n.split(".")[0].startswith("test_")}
    skip |= set(sys.stdlib_module_names)
    for n in sorted(names):
        m = sys.modules.get(n)
        if m is None or n in skip or n.split(".")[0] in skip or getattr(m, "__spec__", None) is None: continue
        try: importlib.reload(m)
        except Exception as exc: logging.getLogger(__name__).debug("module reload failed: %s", type(exc).__name__)


def _mtimes(files, *, env):
    out = {}
    for f in files:
        try: out[str(f)] = os.stat(f).st_mtime
        except OSError: out[str(f)] = 0
    return out


NEVER_QUARANTINE = {"paid_guard"}   # the money stop keeps trying, whatever fails


def guard_duty(st, duty, day=None, *, env):
    """Run one duty. The same failure (duty, type, last traceback frame) opens one ledger row a day; the third failing run
    in a row quarantines the duty until a swarm file in its traceback changes or another release is deployed (logged once). A success clears the streak.
    ImportError/AttributeError/FileNotFoundError get one retry after importlib.reload of the touched modules."""
    day = day or time.strftime("%F", time.gmtime())
    name, src = duty.__name__, pathlib.Path(duty.__code__.co_filename)
    quar, errs = st.setdefault("quarantine", {}), st.setdefault("errkeys", {})
    if name in quar:
        was = quar[name]
        if (str(src) in was and env._mtimes(was) == was if isinstance(was, dict) else env._mtimes([src]) == {str(src): was}): return None
        quar.pop(name)
    err = None
    try: line = duty(st)
    except (ImportError, AttributeError, FileNotFoundError) as e:
        env.reload_touched(e)
        try: line = duty(st)
        except (Exception, SystemExit) as e2: err = e2
    except (Exception, SystemExit) as e2: err = e2   # routing.load reports a bad file as SystemExit
    if err is None:
        for k, r in errs.items():
            if k.split(" ", 1)[0] == name: r["streak"] = 0
        return line
    e = err
    tb = e.__traceback__
    while tb.tb_next: tb = tb.tb_next
    key = f"{name} {type(e).__name__} {pathlib.Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}"
    rec = errs.setdefault(key, {"date": "", "streak": 0}); rec["streak"] += 1
    if rec["date"] != day:
        rec["date"] = day
        try: env.ask_row(st, name, e)
        except Exception as e2: env.flag(st, f"could not open a ledger row: {e2}")
    env.flag(st, f"{name} failed: ERROR {type(e).__name__}: {e}")
    if rec["streak"] >= 3 and name not in env.NEVER_QUARANTINE:
        files, tb = {str(src)}, err.__traceback__   # the fix may land in a module the duty calls, not in this file
        swarm_pkg = pathlib.Path(__file__).resolve().parents[1]
        while tb:
            f = pathlib.Path(tb.tb_frame.f_code.co_filename)
            if tb.tb_frame.f_code.co_name != "guard_duty" and (f.parent == src.parent or swarm_pkg in f.parents): files.add(str(f))
            tb = tb.tb_next
        quar[name] = env._mtimes(files)
        env.log_line(name, f"quarantined {name}")
    return f"ERROR {type(e).__name__}: {e}"


# ---- 9a drops audit: once a day, post only when terminal work still needs a requeue
def drops_duty(st, now=None, *, env):
    """Daily 7-day drops audit. Silent on the bus when clean; a nonzero needs-requeue count retries until posted."""
    now = time.time() if now is None else now
    if now - st.get("drops_audit_at", 0) < 24 * 3600: return ""
    rows = env.drops_audit.scan(env.ROOT, 7)
    needs = [r for r in rows if r["disposition"] == "needs-requeue"]
    if not needs:
        if not env.DRY: st["drops_audit_at"] = now
        return "drops audit clean"
    counts = {}
    for r in needs: counts[r["class"]] = counts.get(r["class"], 0) + 1
    detail = ", ".join(f"{k} {counts[k]}" for k in sorted(counts))
    ids = ", ".join(r["brief"] for r in needs[:12]) + ("..." if len(needs) > 12 else "")
    text = f"swarm drops audit: {len(needs)} needs-requeue ({detail}): {ids}. Run `swarm drops` for the table."
    if env.DRY: return f"dry: would post drops audit: {text[:200]}"
    key = "drops-audit-" + time.strftime("%Y-%m-%d", time.gmtime(now)); to = config.role("launcher")
    if not to or not env.post(st, to, text, key=key): return "drops audit: site.launcher missing" if not to else "drops audit post failed, will retry"
    st["drops_audit_at"] = now
    return f"posted drops audit ({len(needs)} needs-requeue)"

def drops_neverland(st, now=None, *, env):
    """Every tick: class dropped.tsv rows; requeue up to 3 recent LOST branches once (quote the reason). Rows no redo can help
    (report-only, replaced outside the queue, generated output, a redo the queue refused twice) go to their asker in one post per asker."""
    now = time.time() if now is None else now
    rows = env.drops_audit.classify_dropped(env.ROOT, now=now, cache=st.setdefault("drops_landed", {}))
    counts = env.drops_audit.dropped_counts(rows)
    done, reported, acts = st.setdefault("drops_lost_done", {}), st.setdefault("drops_lost_reported", {}), []
    failed, tell = st.setdefault("drops_add_failed", {}), {}
    briefs, taken, queued = env.drops_audit.read_briefs(env.ROOT), env.drops_audit.known_ids(env.ROOT), 0
    seen, bases = set(), set()   # dropped.tsv may hold a branch twice; branch-suffix rows share one redo base
    for r in sorted((x for x in rows if x["class"] == "LOST" and x["time"] and x["time"] > now - 14 * 86400), key=lambda x: (-x["time"], x["branch"])):
        key = r["branch"] if r["branch"] != "-" else (r["brief"] or r["reason"])
        if key in done or key in reported or key in seen: continue
        seen.add(key); rec = env.drops_audit.row_record(r, briefs)
        base = env.drops_audit._redo_base(r.get("brief") or r.get("branch") or "")
        if base and base in bases: done[key] = now; continue
        why = "research/doc-only" if r.get("report_only") else r["detail"] if r["detail"].startswith("successor") else r["reason"]
        tries, err, _at = failed.get(key, (0, "", 0))
        if tries >= 2: why = f"redo refused twice: {err}"
        if r.get("report_only") or r.get("report") or tries >= 2:
            tell.setdefault(env.recipient.resolve(None, rec["text"] if rec else "", config.role("swarm")), []).append((key, why)); continue
        if not rec: acts.append(f"skip {key}: no brief"); done[key] = now; continue
        if queued >= 3: continue
        res = env.drops_audit.build_redo(r, rec, taken, briefs=briefs, root=env.ROOT)
        if res is None: acts.append(f"skip {key}: replaced or redo exists"); done[key] = now; bases.add(base); continue
        tid, rtext = res; bases.add(base)
        if env.DRY: acts.append(f"would queue {tid}"); queued += 1; taken.add(tid); continue
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d) / f"{tid}.md"; f.write_text(rtext)
            rc, out = env.swarm("add", str(f), "--id", tid)
        queued += 1   # a refused add counts too: three tries a tick
        if rc == 0: taken.add(tid); done[key] = now; acts.append(f"queued {tid}")
        else:
            err = next((l.strip() for l in reversed(out.splitlines()) if l.strip()), f"rc={rc}")
            if "already exists" in out: done[key] = now
            else: failed[key] = [tries + 1, err[:300], now]
            acts.append(f"queue failed {tid}: {err}")
    for to, items in ((t, i) for t, i in tell.items() if t):
        by_why = {}
        for key, why in items: by_why.setdefault(re.sub(r"\s+", " ", why)[:200], []).append(key)
        text, sent = "swarm drops: not requeued, redo yourself if still wanted.", []
        for why, keys in by_why.items():
            for i, key in enumerate(keys):
                add = (", " if i else f" [{why}] ") + key.removeprefix("lane/").removesuffix("-swarm")
                if len(text) + len(add) > 3900: break   # the rest goes out next tick
                text += add; sent.append(key)
        if env.DRY: acts.append(f"would report {len(sent)} to {to}"); continue
        if sent and env.post(st, to, text, key="drops-lost-report-" + hashlib.sha1("\n".join([to, *sorted(sent)]).encode()).hexdigest()[:16], limit=4000):
            reported.update(dict.fromkeys(sent, now)); acts.append(f"reported {len(sent)} to {to}")
    for d in (done, reported, failed):
        for k, ts in list(d.items()):
            if d is failed: ts = ts[2]
            if not isinstance(ts, (int, float)) or ts < now - 30 * 86400: d.pop(k, None)
    return "drops " + ", ".join(f"{k} {counts.get(k, 0)}" for k in env.drops_audit.CLASSES) + "; " + ("; ".join(acts) if acts else "nothing requeued")
# ---- review fixes: a "fix first" review gets one fix brief; without it the branch just sits
FIX_DAYS = 7   # an older review is not turned into a brief: its branch has moved on
FIX_PER_RUN = 6

def on_base(repo, base, branch, *, env):
    """The branch's change is already on base (merged, or landed by another route)."""
    merged = env.land_ready.git(repo, "merge-tree", "--write-tree", base, branch)
    return bool(merged) and merged.split()[0] == env.land_ready.git(repo, "rev-parse", f"{base}^{{tree}}")

def landed_branch(repo, branch, *, env):
    """The branch is on any base ref: the train lands on local main, repos with a remote track origin/main, and either may be the one that is current."""
    bases = [b for b in ("origin/main", "origin/master", "main", "master") if env.land_ready.git(repo, "rev-parse", "--verify", "-q", b)]
    return any(env.on_base(repo, b, branch) for b in bases)

def review_fixes(st, now=None, *, env):
    """Queue fx-<job> for each unlanded swarm branch whose latest review asks for a fix."""
    logs, latest, since = [], {}, (time.time() if now is None else now) - env.FIX_DAYS * 86400
    for p in (env.ROOT / "out").glob("rv*.log"):
        m = re.match(r"rv2?-(.+?)(?:-cont|-retry|-rq)*\.[\w-]+\.log$", p.name)   # the lane name may carry digits (hy4free)
        if not m or p.name.endswith(".box.log"): continue
        t = p.stat().st_mtime
        if t >= since: logs.append((t, m[1], p))
    for t, tid, p in sorted(logs, key=lambda x: x[0], reverse=True):   # newest first: a job's older logs are never read once one has an outcome
        if tid in latest: continue
        text = _tp.oc2_plain(p.read_text(errors="replace"))
        if env.land_ready.review_outcome(text)[0]: latest[tid] = (t, p, text)
    dropped, out = env.land_ready.dropped_branches(env.ROOT), []
    for tid, (t, log, text) in sorted(latest.items(), key=lambda kv: kv[1][0]):
        if len(out) >= env.FIX_PER_RUN: break
        branch = f"lane/{tid}-swarm"
        if tid.startswith(("fx-", "res-")) or branch in dropped or not env.land_ready.wants_fix(text): continue
        # one fix per job: an fx- brief, a hand-made <job>2 rebuild or a queued resolver already covers it
        stem = re.sub(r"-\d{4}$", "", tid)   # a rebuild keeps the date suffix last: <job>-fix-MMDD
        globs = (f"{tid}[0-9].md", f"{tid}-fix*.md", f"{stem}-fix*.md", f"{stem}-slim*.md")   # all but fx- begin with stem
        if any(f"{fit_id('fx-', tid)}.md" in names or any(fnmatch.fnmatchcase(n, g) for n in env.land_ready.starting(names, stem) for g in globs)
               for names in (env.land_ready.listing(env.ROOT / d) for d in ("queue", "taken", "done", "queue-merged", "queue-parked"))) \
           or any((env.ROOT / d / f"{p}-{tid}.md").exists() for d in ("queue", "taken", "queue-merged") for p in ("res", "resb")): continue
        brief = next((env.ROOT / "done" / n for n in (f"{log.name.split('.')[0]}.md", f"{tid}.md") if (env.ROOT / "done" / n).exists()), None)
        if not brief: continue
        head = dict(re.findall(r"(?m)^(cwd|repo):\s*(\S+)", brief.read_text(errors="replace")))
        parts = []
        for d in ("done", "taken", "queue", "queue-merged"):
            try: parts.append((env.ROOT / d / f"{tid}.md").read_text(errors="replace"))
            except OSError: pass
        parts.append(brief.read_text(errors="replace"))
        for part in (env.ROOT / "done" / f"{fit_id('rv-', tid)}.md", env.ROOT / "queue" / f"{fit_id('rv-', tid)}.md"):
            try: parts.append(part.read_text(errors="replace"))
            except OSError: pass
        pins = [parse_headers(t)[0] for t in parts]
        lane_line = settings.effective_lane(next((p["lane"] for p in pins if p.get("lane") not in (None, "", "any")), "any"))
        model_line = f"model: {next((p['model'] for p in pins if p.get('model')), '')}\n" if any(p.get("model") for p in pins) else ""
        repo = next((top for d in (head.get("repo"), head.get("cwd")) if d and pathlib.Path(d).is_dir()
                     and (top := env.land_ready.git(d, "rev-parse", "--git-common-dir"))), "")
        if not repo: continue
        repo = os.path.dirname(os.path.realpath(os.path.join(head.get("repo") if head.get("repo") and pathlib.Path(head["repo"]).is_dir() else head["cwd"], repo)))
        base = env.land_ready.base_of(repo)
        if not env.land_ready.git(repo, "rev-parse", "--verify", "-q", branch): continue
        if env.landed_branch(repo, branch): continue
        rv = f"lane/{log.name.split('.')[0]}-swarm"
        also = f" and `git merge {rv}` (the reviewer may have fixed some findings there)" if env.land_ready.git(repo, "rev-parse", "--verify", "-q", rv) else ""
        tail = "\n".join(re.sub(r"\x1b\[[0-9;]*m", "", text).rstrip().splitlines()[-30:])[-3500:]
        fx_id = fit_id("fx-", tid)
        if env.DRY: out.append(f"dry: would queue {fx_id}"); continue
        if env.add_brief(fx_id, f"cwd: {repo}\nlane: {lane_line}\n{model_line}pri: 7\nby: review-fix\n"
                     f"A review said fix first for {branch}. In your worktree `git merge {branch}`{also}, merge {base} and resolve conflicts, "
                     f"then fix the findings that still hold, each with the smallest change and its test. Run the touched tests. Commit.\n"
                     f"Review output (end of {log.name}):\n{tail}\n"):
            out.append(f"queued {fx_id}")
            for rvn in (fit_id("rv-", tid), fit_id("rv2-", tid)):   # the fix supersedes a still-queued review of this branch's older commit
                if (env.ROOT / "queue" / f"{rvn}.md").exists() and env.swarm("drop", rvn, "--why", f"superseded-by:{fx_id}")[0] == 0:
                    out.append(f"dropped {rvn} (superseded-by:{fx_id})")
    return "; ".join(out)   # unreviewed built branches are groom_unreviewed's job now

DAILY_USD = settings.get("tick.daily_usd", {})   # for a day limit that is not a number

# ---- 10 paid guard: the day's billed cost_usd over tick.daily_usd stops paid lanes until the total is at or under the ceiling or the UTC day ends
def day_spend(con, day, lanes=None, *, env):
    """{lane: cost_usd} for the UTC day from the telemetry store jobs; unknown-cost jobs on a payg lane are estimated at that lane's average known cost/job (today's, else its last 50 priced jobs). Plan, promo and free lanes never extrapolate list-price spend."""
    if lanes is None:
        try: lanes = env.sw.load().get("lanes", {})
        except Exception: lanes = None
    src = "cost_source" if "cost_source" in {r[1] for r in con.execute("PRAGMA table_info(jobs)")} else "NULL"
    rows = con.execute(f"SELECT lane, cost_usd, {src} FROM jobs WHERE substr(ended,1,10)=?", (day,)).fetchall()
    out, known, unk = {}, {}, {}
    for lane, c, s in rows:
        if c is None or s == "unknown":
            unk[lane] = unk.get(lane, 0) + 1
        else:
            out[lane] = out.get(lane, 0) + (c or 0); known[lane] = known.get(lane, 0) + 1
    for lane, n in unk.items():
        if lanes is not None and not env.is_paid(lane, lanes.get(lane) or {}, out): continue
        if known.get(lane): each = out[lane] / known[lane]
        elif lanes is not None and src != "NULL":   # nothing priced yet today: the lane's own recent average, not zero
            each = con.execute("SELECT avg(cost_usd) FROM (SELECT cost_usd FROM jobs WHERE lane=? AND cost_usd IS NOT NULL "
                               "AND cost_source NOT IN ('unknown','plan') ORDER BY ended DESC LIMIT 50)", (lane,)).fetchone()[0]
        else: each = None
        if each: out[lane] = out.get(lane, 0) + each * n
    return out

def is_paid(lane, L, spent=None, *, env):
    """Pay-as-you-go lanes only: with "billing" set, only "payg" bills against tick.daily_usd (plan, promo, free stay out); without it, only the routing config "paid": true counts."""
    if L.get("billing") is not None: return str(L["billing"]).lower() == "payg"
    return L.get("paid") is True

def is_promo(lane, L, *, env):
    """Promo lanes ("billing": "promo", the api* lanes) use prepaid credit against tick.promo_usd, never tick.daily_usd."""
    return str(L.get("billing") or "").lower() == "promo"

def cost_line(day, *, env):
    """One-line daily spend summary from the telemetry store (paid lanes against tick.daily_usd, plus estimated share)."""
    if not env.telemetry_file(env.ROOT).exists(): return ""
    conf = env.sw.load(); lanes = conf.get("lanes", {})
    con = env.tele().connect(ro=True)
    try:
        spent = env.day_spend(con, day, lanes)
        cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
        est = con.execute("SELECT coalesce(sum(cost_usd),0) FROM jobs WHERE substr(ended,1,10)=? AND cost_source='estimated'", (day,)).fetchone()[0] if "cost_source" in cols else 0
    finally: con.close()
    limit = float(settings.get("tick.daily_usd", conf))
    paid = sorted(l for l in lanes if env.is_paid(l, lanes[l], spent))
    total = sum(spent.get(l, 0) for l in paid)
    return f"cost {day}: paid ${total:.2f}/${limit:g} ({','.join(paid) or 'none'}), estimated ${est:.2f}, all ${sum(spent.values()):.2f}"

def waste_line(now=None, *, env):
    """One daily line: tokens and hours that led to nothing (jobs not landed), split by duplicate, dropped, failed, person; unknown apart."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        if not env.telemetry_file(env.ROOT).exists(): return ""
        con = env.tele().connect(ro=True)
        try: days = env.tele().waste_day(con, now=now, days=1)
        finally: con.close()
    except Exception:
        return ""
    day = now.astimezone(datetime.timezone.utc).date().isoformat()
    got = days.get(day) or {}
    tok, hrs = sum(v["tokens"] for v in got.values()), sum(v["hours"] for v in got.values())
    parts = [f"{c} {got.get(c, {}).get('tokens', 0)}/{got.get(c, {}).get('hours', 0):.2f}h" for c in ("duplicate", "dropped", "failed", "person")]
    unk = got.get("unknown", {})
    return (f"waste {day}: {tok} tokens / {hrs:.2f} h led to nothing (" + ", ".join(parts)
            + f"; unknown {unk.get('tokens', 0)}/{unk.get('hours', 0):.2f}h)")


def balance_usd(root, gateway, now=None, max_age_s=24 * 3600, *, env):
    """Latest balance_usd for a gateway from provider_costs.tsv (ts, provider, metric, value, source), at most max_age_s old; None when no feed."""
    try: rows = (root / "provider_costs.tsv").read_text(errors="replace").splitlines()
    except OSError: return None
    now = time.time() if now is None else now
    vals = []
    for r in rows:
        p = r.split("\t")
        if len(p) < 4 or p[1] != gateway or p[2] != "balance_usd": continue
        try: ts = _when(p[0])
        except ValueError: continue
        if now - ts.timestamp() > max_age_s: continue
        vals.append(p[3])
    try: v = float(vals[-1]) if vals else None
    except ValueError: return None
    if v is None or v != v or abs(v) == float("inf"): return None
    return v

def _usd(v, default, *, env):
    try: return float(v)
    except (TypeError, ValueError): return default

def under_floor(L, lane, root, *, env):
    """True when the lane's balance is at or under its floor_usd, False when above, None when no floor or no fresh balance
    decides it. An old balance at the floor still counts: money does not come back without a new reading."""
    fl = env._usd(L.get("floor_usd"), None)
    if fl is None: return None
    gw = L.get("gateway") or lane
    bal = env.balance_usd(root, gw)
    if bal is not None: return bal <= fl
    old = env.balance_usd(root, gw, max_age_s=float("inf"))
    return True if old is not None and old <= fl else None

def paid_stops(lanes, spent, tick, root, *, env):
    """{lane: (spend, limit)} for paid lanes stopped now: at or under floor_usd whatever the day's spend; without a floor
    or a fresh balance, when the lane's day spend passes lane.daily_usd (else tick.daily_usd)."""
    out = {}
    for lane in sorted(lanes):
        L = lanes[lane]
        if not env.is_paid(lane, L, spent): continue
        d = L.get("daily_usd")
        if d is None: d = tick.get("daily_usd")
        s, lim = spent.get(lane, 0), env._usd(d, DAILY_USD)
        low = env.under_floor(L, lane, root)
        if low or (low is None and s > lim): out[lane] = (s, lim)
    return out

def paid_guard(st, now=None, *, env):
    """Write PAID_STOP.json (a day limit holds for its UTC day, a floor until this duty clears it) listing the payg lanes stopped by their daily_usd or floor_usd and the promo lanes while the promo total passes tick.promo_usd; delete it when none are stopped. Plan and free lanes are never named."""
    now = time.time() if now is None else now
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    conf = env.sw.load(); lanes = conf["lanes"]; tick = dict(conf.get("tick") or {})
    if (cap := config.burn("paid_usd_day", None)) is not None:   # a burn tier only lowers a day limit, the shared one and each lane's own
        lower = lambda block: {**block, "daily_usd": min(env._usd(block["daily_usd"], DAILY_USD), cap)} if block.get("daily_usd") is not None else block
        tick, lanes = lower({**tick, "daily_usd": env._usd(tick.get("daily_usd"), DAILY_USD)}), {name: lower(lane) for name, lane in lanes.items()}
    promo_limit = tick.get("promo_usd")
    if not env.telemetry_file(env.ROOT).exists(): return ""
    con = env.tele().connect(ro=True)
    try: spent = env.day_spend(con, day, lanes)
    finally: con.close()
    stops = env.paid_stops(lanes, spent, tick, env.ROOT)
    promo = sorted(l for l in lanes if env.is_promo(l, lanes[l]))
    ptotal = sum(spent.get(l, 0) for l in promo)
    promo_stopped = promo if promo_limit is not None and ptotal > float(promo_limit) else []
    stopped = sorted(set(stops) | set(promo_stopped))
    f = env.ROOT / "PAID_STOP.json"
    old = env.jload(f, {}); before = old.get("lanes") if old.get("day") == day else None   # it runs every few minutes: a stop is logged when the set or the day changes
    if stopped:
        total = sum(s for s, _ in stops.values())
        if not total:
            total = sum(spent.get(l, 0) for l in lanes if env.is_paid(l, lanes[l], spent))
        names = ",".join(stopped)
        floor = {l: float(lanes[l]["floor_usd"]) for l in stops if env.under_floor(lanes[l], l, env.ROOT)}
        if not env.DRY:
            rec = {"day": day, "lanes": stopped,
                   "spend": {l: round(s, 4) for l, (s, _) in stops.items()},
                   "limit": {l: lim for l, (_, lim) in stops.items()},
                   "floor": floor,
                   "total": round(total, 4),
                   "promo_limit": float(promo_limit) if promo_limit is not None else None,
                   "promo_total": round(ptotal, 4), "promo_lanes": promo}
            env.put(f.name, json.dumps(rec))
        if stops:
            what = "at or under their floor_usd" if floor else "over their daily_usd"
            env.flag(st, f"paid lanes stopped: {','.join(stops)} {what} {day}")
        if promo_stopped:
            env.flag(st, f"promo lanes stopped: over tick.promo_usd ${float(promo_limit):g} {day}")
        if stopped == before: return ""
        if promo_stopped and not stops:
            return f"STOPPED promo lanes {names}: ${ptotal:.2f} > ${float(promo_limit):g}"
        return f"STOPPED paid lanes {names}: ${total:.2f}"
    if f.exists() and not env.DRY: f.unlink()
    return ""

# ---- provider spend and balances -> provider_costs.tsv (swarm costbench); runway warnings for ops_loop
PRIME_WALLET = settings.SETTINGS["spend.readers"][0]["prime"]["url"]
RUNWAY_DAYS = 3   # a prepaid balance under this many days at its 7-day burn raises an EXCEPTION line


def _when(ts):
    """A provider_costs stamp as an aware datetime."""
    t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def _prov_rows(text, provider, metric="balance_usd"):
    return [(p[0], p[3]) for p in (l.split("\t") for l in text.splitlines()) if len(p) == 5 and p[1:3] == [provider, metric]]


def usage_rows(days, now):
    """(date, usd) per provider day -> today / 7 UTC days / 30 UTC days, and days_observed_7d: UTC days from the first
    day the provider reports through today, at most 7 (a short history divides by what there is, not by 7)."""
    since = lambda n: round(sum(u for d, u in days if d > (now.date() - datetime.timedelta(days=n)).isoformat()), 6)
    first = min((datetime.date.fromisoformat(d) for d, _ in days), default=None)
    return {"spend_today_usd": since(1), "spend_7d_usd": since(7), "spend_30d_usd": since(30), "days_observed_7d": min(7, (now.date() - first).days + 1) if first else 0}


def go_rows(usage):
    """Go meter per window (rolling, weekly, monthly): used percent and resetsAt, as provider_costs rows."""
    return {**{f"go_{k}_used_pct": v["percent"] for k, v in usage.items()}, **{f"go_{k}_resets_at": v["resetsAt"] for k, v in usage.items()}}


def latest(text, provider, metric, now):
    """Newest value of one provider metric if read within 3 h, else None."""
    rows = _prov_rows(text, provider, metric)
    try: return float(rows[-1][1]) if rows and now - _when(rows[-1][0]) <= datetime.timedelta(hours=3) else None
    except ValueError: return None   # a non-numeric cost cell is no reading


def runway_warnings(text, now):
    """Prepaid balances under RUNWAY_DAYS at their burn: 7-day spend / days observed per day.
    Zero burn or no fresh data is no warning. A provider without a balance API is not checked."""
    out = []
    for prov in sorted({p[1] for p in (l.split("\t") for l in text.splitlines()) if len(p) == 5}):
        bal, burn, days = (latest(text, prov, m, now) for m in ("balance_usd", "spend_7d_usd", "days_observed_7d"))
        if None in (bal, burn, days) or days <= 0 or burn <= 0: continue
        if bal / (pd := burn / days) < RUNWAY_DAYS:
            out.append(f"{prov} {bal / pd:.1f} days left: ${bal:.2f} at ${pd:.4f}/day ({days:.0f} observed days, 7-day spend ${burn:.2f})")
    return out


def _site_text(p):
    return secrets.file_value(pathlib.Path(p).expanduser().read_text())


def spend_readers(cfg=None):
    """Configured provider spend readers: name -> {reader, gateway or box_provider or provider, url, key}, from spend.readers."""
    try: return settings.get("spend.readers", cfg)
    except (Exception, SystemExit): return settings.SETTINGS["spend.readers"][0]


def active_readers(cfg):
    """The configured spend readers this installation has: behind a lane's gateway, on a rented box, or from telemetry."""
    lanes = [L for L in (cfg.get("lanes") or {}).values() if isinstance(L, dict)]
    gateways = {L.get("gateway") for L in lanes}
    box_providers = set((cfg.get("sandbox") or {}).get("provider") or ())
    out = {}
    for name, raw in spend_readers(cfg).items():
        if not isinstance(raw, dict): continue
        entry, reader = dict(raw), raw.get("reader")
        if reader == "go":
            ok = entry.get("gateway") in gateways
            keyname = entry.get("key")
            entry["key"] = (lambda k=keyname: _site_text(config.site_path(k))) if keyname else None
            ok = ok and entry["key"] is not None
        elif reader == "agent37":
            ok = entry.get("box_provider", name) in box_providers
            keyname = entry.get("key")
            entry["key"] = (lambda k=keyname: _site_text(config.site_path(k))) if keyname else None
            ok = ok and entry["key"] is not None
        elif reader == "prime":
            gw = entry.get("gateway", name)
            keyed = sorted((L for L in lanes if L.get("gateway") == gw and L.get("key")), key=lambda L: L.get("billing") != "payg")
            ok = bool(keyed)
            if ok:
                ref = keyed[0]["key"]
                entry["key"] = (lambda ref=ref: secrets.get(ref) if ref.startswith(("env:", "file:")) else _site_text(ref))
        elif reader == "hamster":
            ok = entry.get("gateway") in gateways
            entry["key"] = (lambda: "") if ok else None
        elif reader == "zen":
            ok = bool(entry.get("provider"))
            entry["key"] = None
        else:
            ok = False
        if ok: out[name] = entry
    return out


def _read_go(entry, name, ctx):
    url = entry["url"]
    return [(name, url, lambda: go_rows(ctx["get"](url, ctx["key"]())["usage"]))]


def _read_agent37(entry, name, ctx):
    bill, use, get, key, now = entry["billing_url"], entry["usage_url"], ctx["get"], ctx["key"], ctx["now"]
    day_cache = {}
    def get_json(url): return get(url, key())
    def days():
        if "days" not in day_cache: day_cache["days"] = [(d["date"], d["total_micros"] / 1e6) for d in get_json(use)["days"]]
        return day_cache["days"]
    bal = lambda v: {"balance_usd": v}
    return [(name, bill, lambda: bal(get_json(bill)["balance_usd"])),
            (name, use, lambda: usage_rows(days(), now)),
            (name + "_day", use, lambda: {day: round(usd, 6) for day, usd in days()})]


def _read_prime(entry, name, ctx):
    url = entry["url"]
    return [(name, url, lambda: {"balance_usd": ctx["get"](url, ctx["key"]())["balance_usd"]})]


def _read_hamster(entry, name, ctx):
    def bill():
        b = ctx["ham"]("get_billing"); return {"balance_usd": b["available"], "month_to_date_usd": b["monthToDate"]}
    def usage():
        return usage_rows([(d["day"], float(d["amount"])) for d in ctx["ham"]("get_usage")["daily"]], ctx["now"])
    return [(name, hamster.ACCOUNT, bill), (name, hamster.ACCOUNT, usage)]


def _read_zen(entry, name, ctx):
    zen_spend_rows(ctx["root"], ctx["ts"], ctx["out"], name, entry.get("provider"))
    return []


SPEND_READERS = {"go": _read_go, "agent37": _read_agent37, "prime": _read_prime, "hamster": _read_hamster, "zen": _read_zen}


def costbench(root, summary):
    """Hourly (costbench.timer): provider usage and balances -> provider_costs.tsv, opencode tokens/s -> SPEED.tsv, runway warnings."""
    now = datetime.datetime.now(datetime.timezone.utc); out = root / "provider_costs.tsv"; ts = now.strftime("%Y-%m-%dT%H:%MZ")
    cfg = config.load() or {}
    read_providers(ts, out, cfg)
    for name, entry in active_readers(cfg).items():
        if entry.get("reader") == "zen":
            _read_zen(entry, name, {"root": root, "ts": ts, "out": out})
    print(summary())
    if warn := runway_warnings(out.read_text() if out.exists() else "", now):
        print("costbench EXCEPTION runway: " + "; ".join(warn), file=sys.stderr)   # exit 0 (the service must not fail)

def _append_costs(out, ts, name, got, source):
    with out.open("a") as f: f.writelines(f"{ts}\t{name}\t{k}\t{v}\t{source}\n" for k, v in got.items())

def zen_spend_rows(root, ts, out, name="zen", provider=None):
    """Daily spend rows for a pay-as-you-go provider with no balance API, appended to provider_costs.tsv from served jobs."""
    if not telemetry.db_path(root).exists(): return
    try:
        now = _when(ts); days, unpriced = telemetry.zen_days(root, provider), telemetry.zen_unpriced_days(root, provider)
        if not (days or unpriced): return
        cutoff = (now.date() - datetime.timedelta(days=7)).isoformat()
        got = {**usage_rows(days, now), "unpriced_jobs_7d": sum(n for d, n in unpriced if d > cutoff)}
        _append_costs(out, ts, name, got, telemetry.db_path(root).name)
    except (SystemExit, Exception) as e:
        print(f"costbench: {name} not read: {type(e).__name__}", file=sys.stderr)

def read_providers(ts, out, cfg=None):
    """Read-only usage and billing API calls of the configured providers, 1.5 s apart, appended to provider_costs.tsv. Keys are never printed."""
    cfg = config.load() or {} if cfg is None else cfg
    active = active_readers(cfg)
    def get(url, key):
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key, "User-Agent": "swarm-meter"})
        return json.load(urllib.request.urlopen(req, timeout=30))
    def ham(tool): return hamster.call(tool, {"organizationId": hamster.ORG}, url=hamster.ACCOUNT, key="token.json")
    now = _when(ts)
    for name, entry in active.items():
        reader = SPEND_READERS.get(entry.get("reader"))
        if not reader or entry.get("reader") == "zen": continue
        if entry.get("key") is None: continue
        ctx = {"get": get, "key": entry["key"], "now": now, "ham": ham}
        for label, source, read in reader(entry, name, ctx):
            try: _append_costs(out, ts, label, read(), source)
            except (SystemExit, Exception) as e:
                print(f"costbench: {label} not read: {type(e).__name__}", file=sys.stderr)
            time.sleep(1.5)
