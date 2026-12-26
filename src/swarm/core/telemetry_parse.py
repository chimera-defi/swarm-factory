"""Text and log parsing for telemetry: Claude session transcripts, box logs and failure classification; never opens the database."""
import datetime as dt, json, pathlib, re, sqlite3, time

from swarm.core import causes
from swarm.core import paths as _paths
from swarm.core.paths import ROOT

KEY_RE = re.compile(r"(?i)(?:key|token|secret|password|passwd)['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9._+/=-]{12,}|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

# ---- OpenCode 2 `--format json` logs (JSONL events: step_start, tool_use, text, step_finish)
def oc2_events(text):
    """OpenCode 2 JSONL events from a log; [] when the log is not an OpenCode 2 stream."""
    out = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s.startswith("{"): continue
        try: d = json.loads(s)
        except (ValueError, TypeError): continue
        if isinstance(d, dict) and isinstance(d.get("type"), str) and isinstance(d.get("part"), dict) and "sessionID" in d:
            out.append(d)
    return out

def oc2_final(text):
    """Final assistant message from an OpenCode 2 JSONL log: the text parts of its last message."""
    ev = oc2_events(text)
    if not ev: return text or ""
    msgs, cur = [], None
    for d in ev:
        p = d.get("part") or {}
        if d.get("type") == "text" and isinstance(p.get("text"), str):
            mid = p.get("messageID") or d.get("sessionID")
            if mid != cur: msgs.append([p["text"]]); cur = mid
            else: msgs[-1].append(p["text"])
    return "\n".join(msgs[-1]) if msgs else ""

def oc2_plain(text):
    """Readable text of an OpenCode 2 JSONL log (assistant text and errors); a plain log comes back unchanged."""
    ev = oc2_events(text)
    if not ev: return text or ""
    parts = []
    for d in ev:
        p = d.get("part") or {}
        if d.get("type") == "text" and isinstance(p.get("text"), str): parts.append(p["text"])
        elif d.get("type") in ("error", "step_error"):
            e = d.get("error") if isinstance(d.get("error"), dict) else {}
            data = e.get("data") if isinstance(e.get("data"), dict) else {}
            msg = e.get("message") or data.get("message") or p.get("error") or p.get("text")
            if isinstance(msg, str) and msg: parts.append(msg)
    return "\n".join(parts)

def oc2_usage(text):
    """Token totals, tool calls and reported cost from an OpenCode 2 JSONL log's events, else None."""
    ev = oc2_events(text)
    steps = [d for d in ev if d.get("type") == "step_finish"]
    if not steps: return None
    calls = sum(1 for d in ev if d.get("type") == "tool_use")
    ti = to = tr = cr = cw = 0; cost = 0.0; sid = None
    for d in steps:
        sid = sid or d.get("sessionID")
        p = d.get("part") or {}; tok = p.get("tokens") or {}; cache = tok.get("cache") or {}
        ti += int(tok.get("input") or 0); to += int(tok.get("output") or 0); tr += int(tok.get("reasoning") or 0)
        cr += int(cache.get("read") or 0); cw += int(cache.get("write") or 0)
        try: cost += float(p.get("cost") or 0)
        except (TypeError, ValueError): pass
    return dict(inp=ti, out=to, reason=tr, cr=cr, cw=cw, cache=cr + cw, cost=cost, steps=len(steps), tool_calls=calls, session=sid)

def oc2_vals(u):
    """Telemetry job columns from oc2_usage()."""
    if not u: return {}
    return dict(tokens_in=u["inp"], tokens_out=u["out"] + u["reason"], tok_in_fresh=u["inp"], tok_cache_read=u["cr"],
                tok_cache_write=u["cw"], tok_output=u["out"], tok_reasoning=u["reason"], cost_usd=u["cost"] or None,
                tool_calls=u["tool_calls"])

def oc2_log(job, lane, root=None):
    """oc2_usage() of out/<job>.<lane>.log when it is an OpenCode 2 JSONL log, else None."""
    try: text = (pathlib.Path(root or ROOT) / "out" / f"{job}.{lane}.log").read_text(errors="replace")
    except OSError: return None
    return oc2_usage(text)

_DEFAULT_HOME = pathlib.Path.home()
_DEFAULT_CLAUDE = _DEFAULT_HOME / ".claude" / "projects"
HOME = _DEFAULT_HOME
CLAUDE_PROJECTS = _DEFAULT_CLAUDE
CLAUDE_RATES = {  # USD per million tokens: input, output, cache write (1.25x), cache read (0.10x)
    "haiku": (1.0, 5.0, 1.25, 0.10), "sonnet": (3.0, 15.0, 3.75, 0.30), "opus": (5.0, 25.0, 6.25, 0.50),
    "opus-legacy": (15.0, 75.0, 18.75, 1.50), "default": (3.0, 15.0, 3.75, 0.30),
}
CLAUDE_MAX_AGE_D = 3   # ~/.claude/projects holds tens of GB; only transcripts touched in the last days are read (a full scan killed the ingest at ~200 s)
BOX_LOG_HEADERS = ("sandbox agent37 ", "sandbox ssh ")
BOX_TOKENS_RE = re.compile(r"^box-tokens in=(\d+) out=(\d+) cache=(\d+)(?: cr=(\d+) cw=(\d+) reason=(\d+) model=(\S+) variant=(\S+) gen_ms=(\d+) gen_tok=(\d+))? t0=(\d+)(?: tool_calls=(\d+))?\s*$", re.M)
BOX_RES_RE = re.compile(r"^box-resources mem_kb=(\d+) cpu_s=([\d.]+) t0=(\d+)\s*$", re.M)
SUBQ_USAGE_RE = re.compile(r"^subq: \$([\d.]+) \((\d+) in, (\d+) out, ([\d.]+)s\)\s*$", re.M)
NOOP_MODEL_STOPPED = re.compile(r"(?i)model_reply_empty|model did not answer|ended its turn without a response|ended cancelled|model_call_unavailable|no response from|stopped responding|model stopped")
NOOP_TESTS_FAILED = re.compile(r"(?i)\btests?\b[^\n]{0,60}\bfail|\bfail(?:ed|ing)?\b[^\n]{0,40}\btests?\b|failed: \d+|\btests? failed\b|FAILED")
NOOP_REPORT = re.compile(r"(?i)\b(nothing (?:was |has been )?changed|no changes?(?: (?:were |was )?(?:made|needed))?|made no changes|nothing (?:to|needed to) change|nothing needed changing|could\s*not find|couldn't find|cannot find|can't find|unable to find)\b")
REPORT_ONLY_BRIEF = re.compile(r"(?im)^(output|outputs|artifact|collect|paths|report):")
# provider refusal wording only: the tail is worker output, where a bare "quota", "exhaust" or "402" is usually code or prose
BILLING = re.compile(r"(?:http|status(?:[ _]?code)?|error)\W{0,8}402\b|payment required|insufficient[ _](?:credit|balance|quota)|credit[_ ]depleted|credit balance is too low|"
                     r"out[_ ]of[_ ](?:quota|credits)|billing_restricted|balance (?:is empty|exhausted)|resource_exhausted|"
                     r"quota[ _](?:has been |is )?(?:exceeded|exhausted|reached)|exceeded (?:your |the )?(?:current )?quota|"
                     r"hit your usage limit|usage limit (?:has been )?(?:reached|exceeded)|reached (?:your |the )?(?:[\w-]+ ){0,3}usage limit", re.I)

# pushed in by the flat telemetry module (it may import these; this module may not)
brief_reason = None
_cfg_lanes = lambda: {}


_box_is_paid = lambda lane, L, spent=None: str(L.get("billing")).lower() == "payg" if L.get("billing") is not None else L.get("paid") is True

def _claude_projects(home=None, projects=None, root=None, path=None, claude_dir=None):
    """Resolve the Claude projects transcript directory (explicit arg, patched HOME/CLAUDE_PROJECTS, else ~/.claude/projects)."""
    cand = projects or path or root or claude_dir
    if cand is not None:
        p = pathlib.Path(cand).expanduser()
        if (p / ".claude" / "projects").is_dir(): return p / ".claude" / "projects"
        if p.name == ".claude" and (p / "projects").is_dir(): return p / "projects"
        if (p / "projects").is_dir() and p.name != "projects": return p / "projects"
        store_ptr = bool(projects) or bool(path) or bool(claude_dir)
        scan_root = (bool(root) and not store_ptr) or (p / ".claude" / "worktrees").is_dir() or (p / ".git").exists()
        if scan_root and (p / ".claude").is_dir() and not (p / ".claude" / "projects").is_dir() and not (p / "projects").is_dir():
            pass   # a swarm checkout root (.claude holds worktrees, never transcripts): fall through to the default store
        else: return p
    if CLAUDE_PROJECTS != _DEFAULT_CLAUDE: return pathlib.Path(CLAUDE_PROJECTS)
    if HOME != _DEFAULT_HOME:
        p = pathlib.Path(HOME) / ".claude" / "projects"
        if p.exists() or not (ROOT / ".claude" / "projects").exists(): return p
    try: p = pathlib.Path.home() / ".claude" / "projects"
    except Exception: p = _DEFAULT_CLAUDE
    if p.exists(): return p
    for q in (ROOT / ".claude" / "projects", ROOT / "projects"):   # tests may place transcripts under a temp ROOT
        if q.is_dir(): return q
    return p

def claude_rate(model):
    """(input, output, cache_write, cache_read) USD per Mtok for a Claude model id."""
    m = (model or "").lower()
    if "haiku" in m: return CLAUDE_RATES["haiku"]
    if "sonnet" in m: return CLAUDE_RATES["sonnet"]
    if "opus" in m: return CLAUDE_RATES["opus-legacy" if re.search(r"opus[-_.]?(3|4(?![-_.]?[56]))", m) else "opus"]
    return CLAUDE_RATES["default"]

def _claude_num(v):
    try: return float(v)
    except (TypeError, ValueError): return 0.0

def _claude_ts(d, fallback):
    msg = d.get("message") if isinstance(d.get("message"), dict) else {}
    v = d.get("timestamp") or msg.get("timestamp") or d.get("time") or d.get("created_at") or d.get("created")
    if isinstance(v, (int, float)): return float(v) / 1000.0 if v > 1e12 else float(v)
    if isinstance(v, str) and v:
        try:
            t = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
            return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp()
        except ValueError:
            try: return dt.datetime.strptime(v[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
            except ValueError: pass
    return fallback

def _claude_records(projects=None, home=None, root=None, path=None, claude_dir=None, rates=None, max_age_d=None, keys=None):
    """Parsed assistant usage records from Claude Code JSONL transcripts (files modified within max_age_d days, default CLAUDE_MAX_AGE_D), deduped by message id."""
    pdir = _claude_projects(home=home, projects=projects, root=root, path=path, claude_dir=claude_dir)
    out, seen = [], set()
    if not pdir or not pathlib.Path(pdir).is_dir(): return out
    rates = rates or {}; keys = [keys] if isinstance(keys, str) else (keys or []); keys = [str(k).lower() for k in keys if k]
    age_cut = time.time() - (max_age_d if max_age_d is not None else CLAUDE_MAX_AGE_D) * 86400; pp = pathlib.Path(pdir)
    for f in sorted(pp.rglob("*.jsonl")):
        if keys and not any(k in str(f).lower() for k in keys): continue
        try: fallback = f.stat().st_mtime
        except OSError: fallback = 0.0
        if fallback < age_cut: continue
        rel = f.relative_to(pp).parts; project = rel[0] if len(rel) > 1 else f.parent.name   # nested transcripts belong to the project dir
        try: fh = f.open(errors="replace")
        except OSError: continue
        with fh:
          for i, line in enumerate(fh):
            if '"usage"' not in line: continue   # cheap pre-filter: only usage-bearing lines parse (most transcript lines are tool output)
            try: d = json.loads(line)
            except ValueError: continue
            if not isinstance(d, dict): continue
            msg = d.get("message") if isinstance(d.get("message"), dict) else {}; typ = d.get("type")
            if msg.get("role") not in (None, "assistant") or (typ and typ not in ("assistant", "message")): continue
            usage = msg.get("usage") or d.get("usage") or {}
            if not isinstance(usage, dict) or not usage: continue
            model = msg.get("model") or d.get("model") or "unknown"
            if str(model).startswith("<"): continue   # synthetic/placeholder assistant rows carry no spend
            mid = msg.get("id") or d.get("message_id") or d.get("requestId") or d.get("uuid")
            key = ("m", mid) if mid else ("l", str(f), i)
            if key in seen: continue
            seen.add(key)
            inp = int(_claude_num(usage.get("input_tokens", usage.get("input", 0)))); outp = int(_claude_num(usage.get("output_tokens", usage.get("output", 0))))
            cr = usage.get("cache_read_input_tokens", usage.get("cache_read_tokens", 0))
            if not cr and isinstance(usage.get("cache_read"), dict): cr = sum(_claude_num(x) for x in usage["cache_read"].values())
            cw = usage.get("cache_creation_input_tokens", usage.get("cache_write_input_tokens", usage.get("cache_write_tokens", 0)))
            for k in ("cache_creation", "cache_write"):
                if not cw and isinstance(usage.get(k), dict): cw = sum(_claude_num(x) for x in usage[k].values())
            cr, cw = int(_claude_num(cr)), int(_claude_num(cw))
            ri, ro, rw, rr = rates.get(model) or rates.get("default") or (None,) * 4
            if ri is None: ri, ro, rw, rr = claude_rate(model)
            est = (inp * ri + outp * ro + cw * rw + cr * rr) / 1e6
            explicit = d.get("costUSD", d.get("cost_usd"))
            try: explicit = float(explicit) if explicit is not None else 0.0
            except (TypeError, ValueError): explicit = 0.0
            ts = _claude_ts(d, fallback); day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")
            cwd = d.get("cwd") or msg.get("cwd") or ""; sid = d.get("sessionId") or d.get("session_id") or f.stem
            out.append(dict(day=day, model=model, ts=ts, input_tokens=inp, output_tokens=outp, cache_read=cr, cache_write=cw,
                            cost_usd=explicit if explicit > 0 else est, cwd=cwd, path=str(f), project=project, session=str(sid), message=str(mid or "")))
    return out

def claude_stream_totals(days, age_days, projects=None):
    """Per (UTC day, model, project, session) transcript totals: keys match token_report (day, model, project, session, cwd, tin, tout, cr, cw, cost, n)."""
    agg = {}
    for r in _claude_records(projects=projects, max_age_d=max(age_days + 1, 3)):
        if days is not None and r["day"] not in days: continue
        k = (r["day"], r["model"], r["project"], r["session"])
        b = agg.setdefault(k, dict(day=r["day"], model=r["model"], project=r["project"], session=r["session"], cwd=r["cwd"],
                                   tin=0.0, tout=0.0, cr=0.0, cw=0.0, cost=0.0, n=0))
        b["tin"] += r["input_tokens"]; b["tout"] += r["output_tokens"]; b["cr"] += r["cache_read"]; b["cw"] += r["cache_write"]
        b["cost"] += r["cost_usd"]; b["n"] += 1
    return list(agg.values())

def claude_lane(lane, L):
    return (L or {}).get("tool") == "claude" or lane == "haiku"

def claude_job_records(recs, job, st, en, cwd=None):
    """Transcript usage rows for one job: exact time window plus the job/base id in the transcript path, cwd, project or session."""
    cands = [r for r in recs or [] if st.timestamp() - 120 <= r["ts"] <= en.timestamp() + 300]
    if not cands: return []
    keys = [(job or "").lower(), _base(job).lower()]
    if cwd: keys.append(cwd.lower().rstrip("/").replace("/", "-"))
    return [r for r in cands if any(k and k in (r["project"] + " " + r["cwd"] + " " + r["path"] + " " + r["session"]).lower() for k in keys)]

def claude_sums(cl):
    """(input, output, token-column dict) from one job's Claude transcript rows."""
    if not cl: return 0, 0, {}
    cti, cto = sum(r["input_tokens"] for r in cl), sum(r["output_tokens"] for r in cl)
    return cti, cto, dict(tok_in_fresh=cti or None, tok_output=cto or None,
                          tok_cache_read=sum(r["cache_read"] for r in cl) or None, tok_cache_write=sum(r["cache_write"] for r in cl) or None,
                          model_res=next((r["model"] for r in cl if r.get("model") and r["model"] != "unknown"), None))


def claude_job_cost(L, ti, to, reported, ccost, claude_only=True):
    """job_cost with Claude's estimated list cost when a Claude-only job runs on an unpriced non-plan/free lane."""
    cost, csrc, lst = job_cost(L, ti, to, reported)
    if claude_only and ccost > 0 and not ((L or {}).get("plan_usd") and (L or {}).get("plan_period")) and (L or {}).get("price_in") is None and (L or {}).get("price_out") is None and (L or {}).get("billing") not in ("plan", "free"):
        cost, csrc = round(ccost, 8), "estimated"
    return cost, csrc, lst


def claude_job_vals(cl, L):
    """jobs columns from one job's Claude transcript rows; cost follows the lane's billing class."""
    if not cl: return {}
    cti, cto, out = claude_sums(cl)
    out = dict(tokens_in=cti or None, tokens_out=cto or None, **out)
    ccost = sum(r["cost_usd"] for r in cl)
    if ccost > 0:
        cost, csrc, lst = claude_job_cost(L, cti, cto, ccost, ccost)
        out.update(cost_usd=cost, cost_source=csrc, list_usd=lst)
    return out

def _claude_age(days, since, default=None):
    if days is not None: return float(days) + 1
    if isinstance(since, (int, float)): return max(default or CLAUDE_MAX_AGE_D, (time.time() - float(since)) / 86400 + 1)
    return default


def _claude_since(recs, now, days, since):
    if days is None and since is None: return recs
    if since is not None:
        if isinstance(since, (int, float)): cut = float(since)
        else:
            try: cut = dt.datetime.fromisoformat(str(since).replace("Z", "+00:00")).replace(tzinfo=dt.timezone.utc).timestamp()
            except ValueError: cut = 0.0
    else:
        n = now.timestamp() if isinstance(now, dt.datetime) else (float(now) if now is not None else time.time())
        cut = n - float(days) * 86400
    return [r for r in recs if r["ts"] >= cut]


def _claude_group(recs, keys, ti, to, sess_key=None):
    g, sess = {}, {}
    for r in recs:
        k = tuple(r[x] for x in keys)
        d = g.setdefault(k, {**{x: r[x] for x in keys}, "messages": 0, ti: 0, to: 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0})
        d["messages"] += 1; d[ti] += r["input_tokens"]; d[to] += r["output_tokens"]
        d["cache_read"] += r["cache_read"]; d["cache_write"] += r["cache_write"]; d["cost_usd"] += r["cost_usd"]
        if sess_key: sess.setdefault(tuple(r[x] for x in sess_key), set()).add(r["session"])
    return g, sess


def claude_usage(home=None, projects=None, root=None, path=None, claude_dir=None, now=None, days=None, since=None, rates=None):
    """Claude spend from ~/.claude/projects transcripts per UTC day/model (explicit costUSD wins over the estimate)."""
    recs = _claude_since(_claude_records(projects=projects, home=home, root=root, path=path, claude_dir=claude_dir, rates=rates, max_age_d=_claude_age(days, since)), now, days, since)
    g, _ = _claude_group(recs, ("day", "model"), "input_tokens", "output_tokens")
    rows = []
    for d in sorted(g.values(), key=lambda x: (x["day"], x["model"])):
        d["tokens_in"] = d["input_tokens"]; d["tokens_out"] = d["output_tokens"]
        d["cache_read_tokens"] = d["cache_read_input_tokens"] = d["cache_read"]
        d["cache_write_tokens"] = d["cache_write_input_tokens"] = d["cache_creation_input_tokens"] = d["cache_write"]
        d["tokens"] = d["input_tokens"] + d["output_tokens"] + d["cache_read"] + d["cache_write"]
        d["cost_usd"] = round(d["cost_usd"], 6)
        d["est_usd"] = d["usd"] = d["cost"] = d["estimated_usd"] = d["cost_usd"]
        d["date"] = d["day"]; d["n"] = d["messages"]
        rows.append(d)
    return rows

def claude_usage_proj(home=None, projects=None, root=None, path=None, now=None, days=None, since=None, rates=None, max_age_d=2):
    """Per (UTC day, project dir, model) Claude usage (usage fields and dir name only; files touched within max_age_d days); returns (rows, sessions)."""
    recs = _claude_since(_claude_records(projects=projects, home=home, root=root, path=path, rates=rates, max_age_d=_claude_age(days, since, max_age_d)), now, days, since)
    g, sess = _claude_group(recs, ("day", "project", "model"), "tokens_in", "tokens_out", ("day", "project"))
    rows = []
    for k in sorted(g): d = g[k]; d["cost_usd"] = round(d["cost_usd"], 6); rows.append(d)
    return rows, {kk: len(v) for kk, v in sess.items()}

def media_receipt(job, root=None):
    """The media broker receipt for a job, if one exists in out/ (exact id, else base id)."""
    out = pathlib.Path(root or ROOT) / "out"; jp = pathlib.Path(job or "")
    if "/" in str(jp) or "\\" in str(jp): return None
    for j in (job, _paths.CHAIN.sub("", job or "")):
        if not j: continue
        try: d = json.loads((out / f"{j}.media.receipt.json").read_text())
        except (OSError, ValueError): continue
        if isinstance(d, dict): return d
    return None

def settings_of(job, lane, started, tol=120, root=None):
    """run.py's per-job record beside the log (out/<job>.<lane>.json) when it belongs to this run (start times match); else None."""
    try: d = json.loads((pathlib.Path(root or ROOT) / "out" / f"{job}.{lane}.json").read_text())
    except (OSError, ValueError): return None
    try: t = float(d.get("started"))
    except (TypeError, ValueError): return None
    return d if abs(t - started.timestamp()) <= tol else None

def subq_log(job, lane, root=None):
    """(usd, input, output, seconds) from a subq job's last usage line in out/<job>.<lane>.log, else None."""
    if lane != "subq": return None
    try: text = (pathlib.Path(root or ROOT) / "out" / f"{job}.{lane}.log").read_text(errors="replace")
    except OSError: return None
    ms = SUBQ_USAGE_RE.findall(text)
    return (float(ms[-1][0]), int(ms[-1][1]) or None, int(ms[-1][2]) or None, float(ms[-1][3])) if ms else None

def _box_log(job, lane, root=None):
    """The box run's log text for this job, or None: the main log when it is the box's, else the kept .box.log, never both."""
    def _read(name):
        try: return (pathlib.Path(root or ROOT) / "out" / name).read_text(errors="replace")
        except OSError: return None
    for name in (f"{job}.{lane}.log", f"{job}.{lane}.box.log"):
        text = _read(name)
        if text is not None and text.startswith(BOX_LOG_HEADERS): return text
    return None


def _box_window(t0, started, ended):
    s = started.timestamp() if hasattr(started, "timestamp") else float(started)
    e = (ended.timestamp() if hasattr(ended, "timestamp") else float(ended)) if ended is not None else s + 1800
    return s - 120 <= t0 <= e + 60, s, e

def box_line(job, lane, started=None, ended=None, log=True, root=None):
    """Fields of the LAST box-tokens line in a box job's log (.box.log when a host rerun replaced the main log), or None.
    Its T0 must fit the row's start/end so a rerun is not counted twice; a dropped line is noted in TELEMETRY.log."""
    text = _box_log(job, lane, root)
    if text is None: return None
    ms = BOX_TOKENS_RE.findall(text)
    if not ms: return None
    keys = ("in", "out", "cache", "cr", "cw", "reason", "model", "variant", "gen_ms", "gen_tok", "t0", "tool_calls")
    d = {k: (v if k in ("model", "variant") else int(v)) if v else None for k, v in zip(keys, ms[-1])}
    t0 = d["t0"]
    if started is not None:
        ok, s, e = _box_window(t0, started, ended)
        if not ok:
            if not log: return None
            try:   # never silent, and never a STATUS row: clock skew or a missing start row (the window then opens at the end) drops the line
                with open(pathlib.Path(root or ROOT) / "TELEMETRY.log", "a") as fh:
                    fh.write(f"{iso(dt.datetime.now(dt.timezone.utc))}\t{lane}\t{job}\tbox-tokens dropped t0={t0} outside [{s - 120:.0f},{e + 60:.0f}]\n")
            except OSError: pass
            return None
    return d

def box_tokens(job, lane, started=None, ended=None, L=None, root=None):
    """(effective input, output) from the box line, or None. Cache joins input only on paid lanes, so box and host cost of one lane agree."""
    d = box_line(job, lane, started, ended, root=root)
    if d is None: return None
    ti, to = d["in"], d["out"]
    if L and _box_is_paid(lane, L): ti += d["cache"]
    return (ti or None, to or None)

def box_tps(job, lane, started, ended, root=None):
    """Output tokens/s from the box-speed line above the closing box-tokens line (same T0, fitting this row); else None."""
    try: text = (pathlib.Path(root or ROOT) / "out" / f"{job}.{lane}.log").read_text(errors="replace")
    except OSError: return None
    m = text.startswith(BOX_LOG_HEADERS) and re.search(r"^box-speed tps=([\d.]+) t0=(\d+)\nbox-tokens .* t0=\2(?:\nbox-resources .*)?\s*\Z", text, re.M)
    return float(m[1]) if m and started.timestamp() - 120 <= int(m[2]) <= ended.timestamp() + 60 else None

def box_res(job, lane, started=None, ended=None, root=None):
    """Peak RSS (KB) and CPU seconds from a box job's box-resources line, matched by T0 against start/end; else None."""
    text = _box_log(job, lane, root)
    if text is None: return None
    ms = BOX_RES_RE.findall(text)
    if not ms: return None
    mem, cpu, t0 = ms[-1]
    if started is not None and not _box_window(int(t0), started, ended)[0]: return None
    return dict(box_mem_peak_kb=int(mem) or None, box_cpu_s=float(cpu) or None)

def iso(t): return t.strftime("%Y-%m-%dT%H:%MZ")

def _base(tid): return re.sub(r"(-cont|-retry|-rq\d*)+$", "", tid or "")

def scrub(s):
    """KEY_RE redaction, then the unified secret scrubber removes every known key from the text."""
    text = KEY_RE.sub("[redacted]", s or "")
    try:
        from swarm.core import secrets as _secrets
        return _secrets.scrub(text)
    except Exception: return text

def _printable_line(s):
    return bool(s) and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", s)

def clean_lines(text):
    """ANSI-stripped non-empty printable log lines, in order."""
    text = oc2_plain(text)
    return [l for line in (text or "").splitlines() if (l := ANSI_RE.sub("", line).strip()) and _printable_line(l)]

def last_error(tail, fallback=""):
    hit = next((l for l in reversed(clean_lines(tail)) if not l.startswith("box-")), "")   # not the box's own closing resource and token lines
    return scrub(hit or fallback or "")[:200]

def noop_subcause(e, det, lg, text):
    """Fixed rules for the noop sub-cause: model_stopped > tests_failed_no_commit > report_only > no_change_requested."""
    lg = oc2_plain(lg)
    if NOOP_MODEL_STOPPED.search(f"{e} {det} {lg}"): return "model_stopped"
    if NOOP_TESTS_FAILED.search(lg or ""): return "tests_failed_no_commit"
    if REPORT_ONLY_BRIEF.search(text or "") or NOOP_REPORT.search(lg or ""): return "report_only"
    return "no_change_requested"

def timeout_detail(lg, det):
    """job_timeout detail: the last progress time (opencode's last loop/step timestamp) and the last command line ($ line)."""
    text = ANSI_RE.sub("", lg or "")
    stamps = [m.group(1) for m in re.finditer(r"timestamp=(\S+)", text)]
    ts = stamps[-1] if stamps else None
    loop = [m.group(1) for m in re.finditer(r"timestamp=(\S+)[^\n]*\bmessage=loop\b", text)]
    if loop: ts = loop[-1]
    cmd = next((l for l in reversed(clean_lines(lg)) if l.startswith("$")), "")
    parts = ([f"last progress {ts}"] if ts else []) + ([f"last command {cmd}"] if cmd else [])
    return scrub(" | ".join(parts))[:200] if parts else last_error(lg, det)

def concurrent_error(log, model):
    """opencode's own "Too many concurrent" line for this job's provider/model (a line quoted from another job's log does not count), or ''."""
    pid, _, mid = str(model).partition("/")
    m = re.search(rf'(?m)^timestamp=\S+ level=ERROR .*message="stream error" providerID={re.escape(pid)} modelID={re.escape(mid)} .*Too many concurrent.*$', log)
    return m[0] if pid and mid and m else ""

def _match_rules(text, rules):
    for pat, cause, blame in rules:
        if pat.search(text) if hasattr(pat, "search") else re.search(pat, text): return cause, blame
    return None

_BAD_BRIEF_RULES = (
    (r"empty task|not a task", "empty_task", "brief"),
    (r"cwd", "cwd_missing", "brief"),
    (r"lane|pin", "vague_pin", "brief"),
    (r"output", "missing_output", "brief"),
    (r"\bcheck\b|\btest\b", "no_check", "brief"),
)
_HOST_RULES = (
    (r"no space|disk full|enospc|quota exceeded on disk", "disk", "host"),
    (r"load kill|killed by load|host load.{0,20}kill", "load_kill", "host"),
)
_PROVIDER_RULES = (
    (r"\b401\b|unauthori[sz]ed|invalid api key", "auth_401", "provider"),
    (BILLING, "billing_402", "provider"),
    (causes.FORBIDDEN, "forbidden_403", "provider"),
    (r"\b429\b|rate limit|freeusagelimit|too many requests|too many concurrent|model allowance|used its model allowance", "rate_limit_429", "provider"),
    (causes.MODEL_UNAVAILABLE, "model_unavailable", "provider"),
    (r"at most 32,?000 bytes|message (?:is )?too (?:long|large)|payload too large|prompt too long", "brief_too_large", "brief"),
    (r"invalidresponsedata|invalid response data|stream error", "server_5xx", "provider"),
    (r"\bended cancelled\b|request (?:was )?cancelled|operation cancelled", "cancelled", "provider"),
)
_LATE_RULES = (
    (r"gateway timeout|timed out|request timeout", "gateway_timeout", "provider"),
    (r"\b5\d\d\b|internal server error|unexpected server error|overload|bad gateway|service unavailable|connection reset|econn", "server_5xx", "provider"),
)

def classify(e, det, tail, job, brief_bytes=0, sigterm_self=False):
    """(cause class, blame) for a failed STATUS row: blame is brief | swarm | provider | host | lane | self."""
    d, lt = (det or "").lower(), (tail or "").lower()
    both = f"{e} {d} {lt}".lower()
    if e in ("noop", "no_work"): return "noop", "lane"
    if e == "bad brief":
        if brief_reason is not None and (bc := brief_reason.cause(d)): return bc, "brief"   # the named reason run.park/swarm add recorded
        if hit := _match_rules(d, _BAD_BRIEF_RULES): return hit
        return ("brief_too_large", "brief") if ("large" in d or brief_bytes > 50000) else ("bad_format", "brief")
    if e in ("fail missing_output", "fail stale_output", "fail no_receipt"): return "missing_output", "brief"
    if e == "fail check_failed": return "check_failed", "brief"
    if e == "fail shared-checkout": return "shared_checkout", "swarm"   # before the text rules: the log's prose would blame a provider
    if e == "fail priv-report-in-diff": return "priv_report_in_diff", "swarm"
    if e == "stopped": return ("provider_retry", "provider") if d.startswith("provider-retry") else ("stopped_requeued", "restart")
    if re.search(causes.KEY_IN_DIFF.pattern, f"{e} {d}"): return "key_in_diff", "swarm"
    if e in ("oom", "fail rc=-9", "fail rc=137") or re.search(r"out of memory|cannot allocate memory|memoryerror", both): return "oom", "host"
    if e == "fail rc=-15": return "killed_sigterm", "self" if sigterm_self else "host"
    if hit := _match_rules(both, _HOST_RULES): return hit
    if e == "outage": return "provider_outage", "provider"
    if "sandbox" in e.lower(): return "sandbox_error", "swarm"
    if hit := _match_rules(both, _PROVIDER_RULES): return hit
    if e == "fail rc=124":
        # a run that used its whole limit (or a box that stopped growing output) with no gateway/rate/5xx line is a model/provider stall: after 0a25acfe every swarm-side timeout surfaces as a provider line, so a bare timeout is not a swarm bug and must not spawn a fix-swarm brief
        return ("gateway_timeout", "provider") if re.search(r"\b504\b|gateway|\b429\b|\b5\d\d\b", lt) else ("job_timeout", "provider")
    if hit := _match_rules(both, _LATE_RULES): return hit
    if e == "quota": return "billing_402", "provider"
    if re.search(r"rc=(2|127)\b|command not found|no such file|\bconfig\b|serializ|jsondecode|json decode|invalid json|expecting value|pathspec|uv bootstrap|bad paths|snapshot|upload size|worktree add failed|already checked out|requeue race|cannot lock|lock timeout|lock held", both): return "tool_error", "swarm"
    if e.startswith("fail ") and not e.startswith("fail rc="): return "tool_error", "swarm"   # exception from run() before the tool ran, not a worker crash
    if e.startswith("fail"): return "crash", "swarm"
    return "other", "swarm"

def job_cost(L, ti, to, reported=None, *, cache_read=0):
    """(cost_usd, cost_source, list_usd): plan/free bill 0 cash and keep list_usd; payg keeps reported else tokens*price; promo uses tokens*price; unknown stays unknown."""
    rep = float(reported) if reported and reported > 0 else None
    if L is None: return (rep, "reported", rep) if rep else (None, "unknown", None)
    ti, to = ti or 0, to or 0
    billing = L.get("billing")
    priced = L.get("price_in") is not None or L.get("price_out") is not None
    tok = None
    if priced and (ti or to or cache_read):
        tok = round((ti * float(L.get("price_in") or 0) + to * float(L.get("price_out") or 0)
                     + cache_read * float(L.get("price_cache_read") or 0)) / 1e6, 8)
    if billing in ("plan", "free"):
        return 0.0, billing, (rep if rep else tok)
    if billing == "promo" and tok is not None:
        return tok, "estimated", rep
    if rep: return rep, "reported", rep
    if priced:
        if tok is None: return None, "unknown", None
        return tok, "estimated", None
    if L.get("plan_usd") and L.get("plan_period"): return 0.0, "plan", None
    return 0.0, "free", None

# ---- opencode.db messages: tokens and generation time of each assistant message
MIN_GEN_S = 0.2

def net_ms(a0, b0, tools):
    """Message time minus the union of tool intervals clipped to it (still includes time to first token)."""
    busy, edge = 0, a0
    for a, b in sorted(tools):
        a, b = max(a, edge), min(b, b0)
        if b > a: busy, edge = busy + b - a, b
    return b0 - a0 - busy

def _tools(con, sid):
    """{message_id: [(start, end)]} of one session's tool parts, by the part session index."""
    out = {}
    q = "select message_id, json_extract(data,'$.state.time.start'), json_extract(data,'$.state.time.end') from part where session_id=? and json_extract(data,'$.type')='tool'"
    for mid, a, b in con.execute(q, (sid,)):
        if a and b: out.setdefault(mid, []).append((a, b))
    return out

def messages(db, since_ms, sessions=None, net=True):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    hp = net and con.execute("select 1 from sqlite_master where name='part'").fetchone() is not None
    q = f"select json_extract(data,'$.providerID'), json_extract(data,'$.modelID'), data, session_id, time_created, {'id' if hp else 'NULL'} from message where json_extract(data,'$.role') = 'assistant' and time_created >= ?"
    rs = con.execute(q, (since_ms,)).fetchall() if sessions is None else [r for s in sessions for r in con.execute(q + " and session_id = ?", (since_ms, s)).fetchall()]
    tools = {}
    for prov, model, raw, sid, tc, mid in rs:
        d = json.loads(raw); t, tok = d.get("time") or {}, d.get("tokens") or {}; c, out = tok.get("cache") or {}, (tok.get("output") or 0) + (tok.get("reasoning") or 0)
        total = tok.get("total") or (tok.get("input") or 0) + out + sum(c.get(k) or 0 for k in ("read", "write"))
        done = t.get("completed") and t.get("created"); dur = (t["completed"] - t["created"]) / 1000 if done else 0
        if hp and sid not in tools: tools[sid] = _tools(con, sid)
        gen = net_ms(t["created"], t["completed"], tools[sid].get(mid, ())) / 1000 if done and hp else dur
        yield prov or "?", model or "?", {"out": out, "total": total, "dur": dur or None, "gen": gen, "net": bool(hp), "cost": d.get("cost") or 0, "sid": sid, "t": tc}
    con.close()

def gen_stats(ms):
    """(gen_tokens, gen_s, speed_basis) over the same messages; job speed is gen_tokens/gen_s, never wall time."""
    u = [m for m in ms if m["out"] and m["gen"] >= MIN_GEN_S]
    return sum(m["out"] for m in u), sum(m["gen"] for m in u), "msg_net" if u and all(m["net"] for m in u) else "msg_incl_tool" if u else None

HAMSTER_RE = re.compile(r"^hamster: wall=([\d.]+)s spent=\$([\d.]+) balance=\$([\d.]+) model=(\S+)(?: tool_calls=(\d+))?(?: tokens=in=(\d+))?(?: out=(\d+))?(?: tokens=out=(\d+))?(?: tokens~est=(\d+))?(?: prompt_bytes=(\d+) answer_bytes=(\d+))?\s*$", re.M)

def hamster_line(text):
    """Last `hamster: wall=.. spent=$.. balance=$.. model=..` line: optionally followed by a reported tool count, measured reply tokens or a brief/answer-byte estimate."""
    ms = HAMSTER_RE.findall(text or "")
    if not ms: return None
    wall, spent, balance, model, calls, tin, tout, toutonly, est, pb, ab = ms[-1]
    out = dict(wall_s=float(wall), cost_usd=float(spent), balance_usd=float(balance), model_res=model, tool_calls=int(calls) if calls else None,
               est_in=int(pb) // 4 if pb else None, est_out=int(ab) // 4 if ab else None)
    if tin or tout or toutonly:
        out.update(tokens_in=int(tin) if tin else None, tokens_out=int(tout or toutonly) if (tout or toutonly) else None)
    if est: out["tokens_est"] = int(est)
    return out

def devin_usage(text):
    """Usage fields a devin/devinhaiku log actually prints (JSON usage object or key=value tokens/tool_calls/tps lines); {} when none."""
    out = {}
    for line in (text or "").splitlines():
        s = line.strip(); pairs = ()
        if s.startswith("{") and "usage" in s:
            try: d = json.loads(s)
            except ValueError: continue
            u = d.get("usage") if isinstance(d.get("usage"), dict) else d
            if isinstance(u, dict):
                pairs = (("input_tokens", ("input_tokens", "prompt_tokens")), ("output_tokens", ("output_tokens", "completion_tokens")),
                         ("cache_read", ("cache_read_input_tokens", "cache_read_tokens")), ("cache_write", ("cache_creation_input_tokens", "cache_write_tokens")),
                         ("tool_calls", ("tool_calls",)), ("tps", ("tps", "tokens_per_s")), ("cost_usd", ("cost_usd", "costUSD")))
                for k, names in pairs:
                    for n in names:
                        if isinstance(u.get(n), (int, float)) and not isinstance(u.get(n), bool):
                            out.setdefault(k, float(u[n]) if k in ("tps", "cost_usd") else int(u[n])); break
        if (m := re.search(r"\btokens?\s+in=(\d+)\s+out=(\d+)(?:.*?\b(?:tps|tok/s)=([\d.]+))?", s)):
            out.setdefault("input_tokens", int(m[1])); out.setdefault("output_tokens", int(m[2]))
            if m[3]: out.setdefault("tps", float(m[3]))
        for key, pat in (("input_tokens", r"\b(?:input_tokens|tokens_in|tokens_in_fresh)=(\d+)"), ("output_tokens", r"\b(?:output_tokens|tokens_out)=(\d+)"),
                         ("tool_calls", r"\btool_calls=(\d+)"), ("tps", r"\b(?:tps|tok/s)=([\d.]+)"), ("cost_usd", r"\b(?:cost_usd|spent_usd)=([\d.]+)")):
            if (m := re.search(pat, s, re.I)): out.setdefault(key, float(m[1]) if key in ("tps", "cost_usd") else int(m[1]))
    return out

def usage_note(tool, lane=None, found=None):
    """Explicit unsupported/no-data marker for what a tool's log does not expose, and the estimated marker for brief/answer-byte token estimates; None when nothing is known missing."""
    if tool not in ("hamster", "devin"): return None
    f = found or {}
    est = f.get("tokens_est") is not None and not any(f.get(k) is not None for k in ("tokens_in", "input_tokens", "tok_in_fresh", "tokens_out"))
    label = f"{tool}/{lane}" if lane and lane != tool else tool
    if est:
        rest = [n for n, ok in (("tps", f.get("tps") is not None), ("tool_calls", f.get("tool_calls") is not None)) if not ok]
        base = f"estimated: {label} tokens~ from brief and answer bytes only, never mixed with measured totals"
        return base + (f"; no {','.join(rest)}" if rest else "")
    measured = any(f.get(k) is not None for k in ("tokens_in", "input_tokens", "tok_in_fresh", "tokens_out"))
    missing = [n for n, ok in (("tokens", measured),
                 ("tps", f.get("tps") is not None), ("tool_calls", f.get("tool_calls") is not None)) if not ok]
    if not missing: return None
    if tool == "hamster" and f.get("tool_calls") is None and not measured: return f"unsupported: {label} log exposes cost/wall/model only; no {','.join(missing)}"
    if len(missing) == 3: return f"no-data: {label} log exposes no tokens/tps/tool_calls"
    return f"unsupported: {label} log exposes only some usage; no {','.join(missing)}"

def tool_log_vals(tool, text, lane=None):
    """jobs columns (and usage_note) from what a hamster/devin log actually exposes; absent fields stay None, never zero-looking."""
    if tool == "hamster":
        h = hamster_line(text); out = {}
        if h:
            if h["cost_usd"] > 0: out.update(cost_usd=h["cost_usd"], cost_source="reported")
            if h["model_res"]: out["model_res"] = h["model_res"]
            if h["tool_calls"] is not None: out["tool_calls"] = h["tool_calls"]
            if h.get("tokens_in") is not None or h.get("tokens_out") is not None:
                out.update(tokens_in=h.get("tokens_in"), tokens_out=h.get("tokens_out"))
            elif h.get("tokens_est") is not None: out["tokens_est"] = h["tokens_est"]
        out["usage_note"] = usage_note(tool, lane, out)
        if h and h["est_in"] is not None:   # never in the token columns: its own steps are hidden, so this is far below what it used
            out["usage_note"] = f"{out['usage_note'] or ''}; estimated text only in={h['est_in']} out={h['est_out']}".lstrip("; ")
        return out
    if tool == "devin":
        u = devin_usage(text); out = {}
        if u.get("input_tokens") is not None: out.update(tokens_in=u["input_tokens"], tok_in_fresh=u["input_tokens"])
        if u.get("output_tokens") is not None: out.update(tokens_out=u["output_tokens"], tok_output=u["output_tokens"])
        if u.get("cache_read") is not None: out["tok_cache_read"] = u["cache_read"]
        if u.get("cache_write") is not None: out["tok_cache_write"] = u["cache_write"]
        if u.get("tool_calls") is not None: out["tool_calls"] = u["tool_calls"]
        if u.get("tps") is not None: out["tps"] = u["tps"]
        if u.get("cost_usd"): out.update(cost_usd=u["cost_usd"], cost_source="reported")
        out["usage_note"] = usage_note(tool, lane, u)
        return out
    return {}
