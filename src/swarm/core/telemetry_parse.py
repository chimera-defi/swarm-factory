"""Text and log parsing for telemetry: Claude session transcripts, box logs and failure classification; never opens the database."""
import datetime as dt, functools, json, os, pathlib, re, sqlite3, statistics, time

from swarm.core import causes, settings, tools
from swarm.core import paths as _paths
from swarm.core.paths import ROOT

KEY_RE = re.compile(r"(?i)(?:key|token|secret|password|passwd)['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9._+/=-]{12,}|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
OC2_ERROR_RE = re.compile(r"^timestamp=\S+ level=ERROR\b")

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
    parts, stream_errors = [], []
    for line in (text or "").splitlines():
        s = line.strip()
        if OC2_ERROR_RE.match(s): stream_errors.append(s)
    for d in ev:
        p = d.get("part") or {}
        if d.get("type") == "text" and isinstance(p.get("text"), str): parts.append(p["text"])
        elif d.get("type") in ("error", "step_error"):
            e = d.get("error") if isinstance(d.get("error"), dict) else {}
            data = e.get("data") if isinstance(e.get("data"), dict) else {}
            msg = e.get("message") or data.get("message") or p.get("error") or p.get("text")
            if isinstance(msg, str) and msg: parts.append(msg)
    return "\n".join(parts + stream_errors)

_TOOL_BLOCK = re.compile(r"(?s)\x1b\[[0-9;]*m[$←→✱✗#] \x1b\[[0-9;]*m.*?(?=\x1b\[0m|\Z)")

def worker_text(text):
    """The worker's own text from a log: assistant messages, never tool calls or their output."""
    if oc2_events(text): return oc2_plain(text)
    s = text or ""
    return _TOOL_BLOCK.sub("", s) if _TOOL_BLOCK.search(s) else s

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
CLAUDE_MAX_AGE_D = 3   # ~/.claude/projects holds tens of GB; only transcripts touched in the last days are read (a full scan killed the ingest at ~200 s)
BOX_LOG_HEADERS = ("sandbox agent37 ", "sandbox ssh ")
BOX_TOKENS_RE = re.compile(r"^box-tokens in=(\d+) out=(\d+) cache=(\d+)(?: cr=(\d+) cw=(\d+) reason=(\d+) model=(\S+) variant=(\S+) gen_ms=(\d+) gen_tok=(\d+))? t0=(\d+)(?: tool_calls=(\d+))?(?: write_ms=(\d+) write_tok=(\d+) ttft_ms=(\d+))?\s*$", re.M)
BOX_RES_RE = re.compile(r"^box-resources mem_kb=(\d+) cpu_s=([\d.]+) t0=(\d+)\s*$", re.M)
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
    """(input, output, cache_write, cache_read) USD per Mtok from `prices.models`: the longest listed name inside the model id; None when none is."""
    prices, m = settings.get("prices.models"), (model or "").lower()
    row = next((prices[k] for k in sorted(prices, key=len, reverse=True) if k.lower() in m), None)
    return row and (row["in"], row["out"], row.get("cache_write", 1.25 * row["in"]), row.get("cache", row["in"]))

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

def _claude_files(pp, max_age_d=None):
    """(path, stat) of transcript files inside the age window, in the same order _claude_records reads them."""
    age_cut = time.time() - (max_age_d if max_age_d is not None else CLAUDE_MAX_AGE_D) * 86400
    for f in sorted(pp.rglob("*.jsonl")):
        try: st = f.stat()
        except OSError: continue
        if st.st_mtime >= age_cut: yield f, st


def _claude_cost(model, inp, outp, cw, cr, explicit, rates):
    """Transcript cost: an explicit positive cost wins, else the current price table estimate."""
    ri, ro, rw, rr = rates.get(model) or rates.get("default") or (None,) * 4
    if ri is None: ri, ro, rw, rr = rates[model] = claude_rate(model) or (0,) * 4   # no price: the cost stays 0, which reads as unknown
    return explicit if explicit > 0 else (inp * ri + outp * ro + cw * rw + cr * rr) / 1e6


def _claude_file_records(f, pp, st, rates):
    """(dedup key, line number, record, explicit cost) tuples of one transcript, before cross-file dedupe."""
    try: fh = f.open(errors="replace")
    except OSError: return []
    rel = f.relative_to(pp).parts; project = rel[0] if len(rel) > 1 else f.parent.name   # nested transcripts belong to the project dir
    out = []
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
        inp = int(_claude_num(usage.get("input_tokens", usage.get("input", 0)))); outp = int(_claude_num(usage.get("output_tokens", usage.get("output", 0))))
        cr = usage.get("cache_read_input_tokens", usage.get("cache_read_tokens", 0))
        if not cr and isinstance(usage.get("cache_read"), dict): cr = sum(_claude_num(x) for x in usage["cache_read"].values())
        cw = usage.get("cache_creation_input_tokens", usage.get("cache_write_input_tokens", usage.get("cache_write_tokens", 0)))
        for k in ("cache_creation", "cache_write"):
            if not cw and isinstance(usage.get(k), dict): cw = sum(_claude_num(x) for x in usage[k].values())
        cr, cw = int(_claude_num(cr)), int(_claude_num(cw))
        explicit = d.get("costUSD", d.get("cost_usd"))
        try: explicit = float(explicit) if explicit is not None else 0.0
        except (TypeError, ValueError): explicit = 0.0
        ts = _claude_ts(d, st.st_mtime); day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")
        cwd = d.get("cwd") or msg.get("cwd") or ""; sid = d.get("sessionId") or d.get("session_id") or f.stem
        rec = dict(day=day, model=model, ts=ts, input_tokens=inp, output_tokens=outp, cache_read=cr, cache_write=cw,
                   cost_usd=None, cwd=cwd, path=str(f), project=project, session=str(sid), message=str(mid or ""))
        rec["cost_usd"] = _claude_cost(model, inp, outp, cw, cr, explicit, rates)
        out.append((key, i, rec, explicit))
    return out


def _claude_records(projects=None, home=None, root=None, path=None, claude_dir=None, rates=None, max_age_d=None, keys=None):
    """Parsed assistant usage records from Claude Code JSONL transcripts (files modified within max_age_d days, default CLAUDE_MAX_AGE_D), deduped by message id."""
    pdir = _claude_projects(home=home, projects=projects, root=root, path=path, claude_dir=claude_dir)
    out, seen = [], set()
    if not pdir or not pathlib.Path(pdir).is_dir(): return out
    rates = dict(rates or {}); keys = [keys] if isinstance(keys, str) else (keys or []); keys = [str(k).lower() for k in keys if k]
    pp = pathlib.Path(pdir)
    for f, st in _claude_files(pp, max_age_d):
        if keys and not any(k in str(f).lower() for k in keys): continue
        for key, _line, rec, _explicit in _claude_file_records(f, pp, st, rates):
            if key in seen: continue
            seen.add(key); out.append(rec)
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

def claude_lane(L):
    """True when this lane's usage is in Claude Code's session files."""
    return tools.of(L or {}).session_files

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


def claude_usage(home=None, projects=None, root=None, path=None, claude_dir=None, now=None, days=None, since=None, rates=None, records=None):
    """Claude spend from ~/.claude/projects transcripts per UTC day/model (explicit costUSD wins over the estimate)."""
    recs = _claude_since(records if records is not None else _claude_records(projects=projects, home=home, root=root, path=path, claude_dir=claude_dir, rates=rates, max_age_d=_claude_age(days, since)), now, days, since)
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

def claude_usage_proj(home=None, projects=None, root=None, path=None, now=None, days=None, since=None, rates=None, max_age_d=2, records=None):
    """Per (UTC day, project dir, model) Claude usage (usage fields and dir name only; files touched within max_age_d days); returns (rows, sessions)."""
    recs = _claude_since(records if records is not None else _claude_records(projects=projects, home=home, root=root, path=path, rates=rates, max_age_d=_claude_age(days, since, max_age_d)), now, days, since)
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
    """The runner's per-job record beside the log (out/<job>.<lane>.json) when it belongs to this run (start times match); else None."""
    try: d = json.loads((pathlib.Path(root or ROOT) / "out" / f"{job}.{lane}.json").read_text())
    except (OSError, ValueError): return None
    try: t = float(d.get("started"))
    except (TypeError, ValueError): return None
    return d if abs(t - started.timestamp()) <= tol else None

def log_totals(job, lane, tool, root=None):
    """(usd, input, output, seconds) from the closing line of a tool that states them, else None."""
    try: text = (pathlib.Path(root or ROOT) / "out" / f"{job}.{lane}.log").read_text(errors="replace")
    except OSError: return None
    return tools.of(tool).totals(text)

def _box_log(job, lane, root=None):
    """The box run's log text for this job, or None: the main log when it is the box's, else the kept .box.log, never both."""
    def _read(name):
        try: return (pathlib.Path(root or ROOT) / "out" / name).read_text(errors="replace")
        except OSError: return None
    for name in (f"{job}.{lane}.log", f"{job}.{lane}.box.log"):
        text = _read(name)
        if text is not None and text.startswith(BOX_LOG_HEADERS): return text
    return None


def _box_log_mtime(job, lane, root=None):
    """st_mtime of the box log _box_log reads, else None."""
    for name in (f"{job}.{lane}.log", f"{job}.{lane}.box.log"):
        p = pathlib.Path(root or ROOT) / "out" / name
        try:
            if p.read_text(errors="replace").startswith(BOX_LOG_HEADERS): return p.stat().st_mtime
        except OSError: pass
    return None


def _box_window(t0, started, ended):
    s = started.timestamp() if hasattr(started, "timestamp") else float(started)
    e = (ended.timestamp() if hasattr(ended, "timestamp") else float(ended)) if ended is not None else s + 1800
    return s - 120 <= t0 <= e + 60, s, e

_EPILOGUE = (re.compile(r"^/tmp/\S+: line \d+:\s+\d+ (?:Killed|Terminated)"), "box work could not be read back")
BOX_SPEED_RE = re.compile(r"^box-speed tps=([\d.]+) t0=(\d+)\s*$", re.M)


def _epilogue_clean(text, start):
    """True when only the wrapper/host epilogue follows text[start:]: blank lines, the sampler's box-resources line,
    a bash kill notice of the wrapper's own shell, or the host read-back note. Later box-tokens lines are ignored: a
    line quoted inside the run log sits between the job output and this trailer."""
    tail = BOX_TOKENS_RE.sub("", text[start:]).splitlines()
    return all((not (l := ln.strip())) or BOX_RES_RE.fullmatch(l) or _EPILOGUE[0].match(l) or l.startswith(_EPILOGUE[1]) for ln in tail)


def _speed_above(text, m):
    """True when the wrapper's own box-speed line (same t0) sits directly above the match, epilogue lines between allowed."""
    t0 = m.groups()[10]
    for l in reversed(text[:m.start()].splitlines()):
        s = l.strip()
        if not s or BOX_RES_RE.fullmatch(s) or _EPILOGUE[0].match(s) or s.startswith(_EPILOGUE[1]): continue
        sm = BOX_SPEED_RE.fullmatch(s)
        return bool(sm and sm.group(2) == str(t0))
    return False


SAMPLER_LAG_S = 120


def _wrapper_trailer(text, mtime=None):
    """The box-tokens match the box wrapper itself wrote: the log's last closing line that carries the wrapper's own
    box-speed t0 above it, else its full-field closing line tied to the sampler's t0 when the wrapper measured no speed.
    The wrapper prints its trailer after `cat` of the job output (agent37 opencode_cmd), so its own line is the log's last
    box-tokens line that closes the log; a line quoted inside the run log (a tool printing another job's log) sits in the
    job output before that trailer, and one at the end of a log the wrapper's python never closed has no sampler t0 of
    this job behind it."""
    # The sampler starts a little before the wrapper stamps its own t0 (usually 1-2 s), so the two are compared with that
    # lag allowed. A closing line no sampler start of this job explains is another job's copy: drop it before choosing, so
    # it can neither be charged nor push the wrapper's own trailer out of the candidates.
    res = {int(r[2]) for r in BOX_RES_RE.findall(text)}
    ms = [m for m in BOX_TOKENS_RE.finditer(text) if _epilogue_clean(text, m.end()) and (not res or any(0 <= int(m.group(11)) - r <= SAMPLER_LAG_S for r in res))]
    if not ms: return None
    full = [i for i, m in enumerate(ms) if m.group(7) is not None]
    head = ms[full[-1]:] if full else ms   # the wrapper always prints reason=; its trailer is the last full-field closing
    for m in reversed(head):
        if (m.group(7) is not None or not full) and _speed_above(text, m): return m
    if not BOX_SPEED_RE.search(text) and mtime is not None and time.time() - mtime > 2 * 86400:
        return head[-1]   # an old log from before the wrapper printed reason=
    return next((m for m in reversed(head) if m.group(7) is not None), None)


def box_line(job, lane, started=None, ended=None, log=True, root=None):
    """Fields of the box wrapper's own closing box-tokens line (.box.log when a host rerun replaced the main log) whose T0 fits
    the row's start/end, or None; quoted lines from other jobs are skipped, and a dropped line is noted in TELEMETRY.log."""
    text = _box_log(job, lane, root)
    if text is None: return None
    m = _wrapper_trailer(text, _box_log_mtime(job, lane, root))
    if m is None: return None
    keys = ("in", "out", "cache", "cr", "cw", "reason", "model", "variant", "gen_ms", "gen_tok", "t0", "tool_calls", "write_ms", "write_tok", "ttft_ms")
    d = {k: (v if k in ("model", "variant") else int(v)) if v else None for k, v in zip(keys, m.groups())}
    if started is None: return d
    if _box_window(d["t0"], started, ended)[0]: return d
    if log:
        t0 = d["t0"]; s, e = _box_window(t0, started, ended)[1:]
        try:   # never silent, and never a STATUS row: clock skew or a missing start row (the window then opens at the end) drops the line
            with open(pathlib.Path(root or ROOT) / "TELEMETRY.log", "a") as fh:
                fh.write(f"{iso(dt.datetime.now(dt.timezone.utc))}\t{lane}\t{job}\tbox-tokens dropped t0={t0} outside [{s - 120:.0f},{e + 60:.0f}]\n")
        except OSError: pass
    return None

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

def concurrent_limit(log):
    """The provider's concurrent-request limit N from a "Too many concurrent requests ... (limit: N)" line, or None."""
    m = re.search(r"Too many concurrent requests[^\n]*\(limit: (\d+)\)", log or "")
    return int(m[1]) if m else None

def concurrent_limit_own(log, model):
    """N from this job's own providerID/modelID "Too many concurrent requests ... (limit: N)" line, last such line wins; a line quoted from another job's provider does not count."""
    pid, _, mid = str(model).partition("/")
    if not (pid and mid): return None if "providerID=" in (log or "") else concurrent_limit(log)
    m = None
    for mm in re.finditer(rf'(?m)^.*providerID={re.escape(pid)} modelID={re.escape(mid)}[^\n]*Too many concurrent requests[^\n]*\(limit: (\d+)\).*$', log or ""):
        m = mm
    if m: return int(m[1])
    if "providerID=" not in (log or ""): return concurrent_limit(log)
    return None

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
    (r"free[ _-]?usage[ _-]?limit", "rate_limit_429", "provider"),
    (BILLING, "billing_402", "provider"),
    (causes.FORBIDDEN, "forbidden_403", "provider"),
    (r"\b429\b|rate limit|too many requests|too many concurrent|model allowance|used its model allowance", "rate_limit_429", "provider"),
    (causes.MODEL_UNAVAILABLE, "model_unavailable", "provider"),
    (r"at most 32,?000 bytes|message (?:is )?too (?:long|large)|payload too large|prompt too long", "brief_too_large", "brief"),
    (r"invalidresponsedata|invalid response data|stream error", "server_5xx", "provider"),
    (r"\bended cancelled\b|request (?:was )?cancelled|operation cancelled", "cancelled", "provider"),
    (r"\bbox (?:lost|reboot(?:ed)?|was rebooted|restarted)\b|\bsandbox (?:lost|reboot(?:ed)?)\b|\binstance \S* ?not found\b", "sandbox_error", "swarm"),
)
_LATE_RULES = (
    (r"gateway timeout|timed out|request timeout", "gateway_timeout", "provider"),
    (r"\b5\d\d\b|internal server error|unexpected server error|overload|bad gateway|service unavailable|connection reset|econn", "server_5xx", "provider"),
)
_SANDBOX_LOG_RULES = (
    (r"(?m)^hamster: (?:sandbox )?ask \S+ ended input_required:", "input_required", "swarm"),
    (r"(?m)^hamster: sandbox ", "sandbox_error", "swarm"),
    (r"\A(?:[ \t]*sandbox \S+ \S+ rc=-?[1-9]\d*[ \t]*\n*)+\Z", "sandbox_error", "swarm"),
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
    if e == "fail blocked": return "blocked", "brief"   # a blocked gate verdict, not a tool failure quoted in its report
    if e == "fail zdr_refused": return "zdr_refused", "provider"   # fail-closed by design (no zero-retention path): a route refusal, not a tool error
    if e.startswith("fail missing tool "): return "missing_tool", "host"   # the lane's program is absent on this machine: env, before the tool ran
    if e.startswith("fail no systemd"): return "missing_systemd", "host"   # systemd-run --user refused every checkout lane: env refusal, no tool ran, no log
    if e == "fail token_cap": return "token_cap", "lane"   # the job hit its own token cap: work kept and parked by design
    if e == "fail cost_cap": return "cost_cap", "lane"   # the job hit its lane's job_usd cap: stopped by design before any tool error
    if e.startswith("fail preflight:"): return e.removeprefix("fail ").split()[0], "brief"
    if e == "fail shared-checkout": return "shared_checkout", "swarm"   # before the text rules: the log's prose would blame a provider
    if e == "fail priv-report-in-diff": return "priv_report_in_diff", "brief"   # the job committed a private report itself; swarm no longer asks for it and drops a committed one
    if e == "stopped" and d.startswith("cancelled"): return "cancelled", "self"   # someone stopped it on purpose
    if e == "stopped":
        if d.startswith("provider-retry"): return "provider_retry", "provider"
        # a zero-retention or model-not-found stop is a by-design route to the next lane, not a restart cut
        if d.startswith(("cmd_zdr_no_providers", "model not found")): return "provider_retry", "provider"
        # the graceful service-stop receipts (restart/deploy drain: WIP saved, requeue or -cont) are by design, not failures
        if d.split(" saved")[0].strip() in ("requeued", "cont queued", "parked cont cap"): return "restart_stopped", "restart"
        return "stopped_requeued", "restart"
    if re.search(causes.KEY_IN_DIFF.pattern, f"{e} {d}"): return "key_in_diff", "swarm"
    if causes.OPERATOR_STOP.search(both): return "cancelled", "self"   # a kill/hang the text says the operator stopped
    if e in ("fail rc=-15", "fail rc=143"): return ("cancelled", "self") if sigterm_self else ("stopped_requeued", "restart")   # SIGTERM is a service stop, not a crash
    if hit := _match_rules(both, _HOST_RULES): return hit
    if e == "outage": return "provider_outage", "provider"
    if "sandbox" in e.lower(): return "sandbox_error", "swarm"
    if hit := _match_rules(both, _PROVIDER_RULES): return hit
    if e == "fail rc=124":
        # a run that used its whole limit (or a box that stopped growing output) with no gateway/rate/5xx line is a model/provider stall: after 0a25acfe every swarm-side timeout surfaces as a provider line, so a bare timeout is not a swarm bug and must not spawn a fix-swarm brief
        return ("gateway_timeout", "provider") if re.search(r"\b504\b|gateway|\b429\b|\b5\d\d\b", lt) else ("job_timeout", "provider")
    if hit := _match_rules(both, _LATE_RULES): return hit
    if e == "quota": return "billing_402", "provider"
    if hit := _match_rules(lt, _SANDBOX_LOG_RULES): return hit   # header-only box/hamster delivery failures are not worker crashes
    if e in ("oom", "fail rc=-9", "fail rc=137") or causes.OOM_TEXT.search(both) or causes.OOM.search(both): return "oom", "host"   # bare SIGKILL/rc=137 only after the text rules: a timeout, stop or box reboot keeps its own cause
    if re.search(r"rc=(2|127)\b|command not found|no such file|jsondecode|json decode|invalid json|expecting value|"
                 r"\b(?:error|failed|failure|invalid|missing|bad|cannot|can't|unable to|unexpected)\b[^\n]{0,40}(?:config(?:uration)?|serializ\w*|snapshot|bootstrap)\b|"
                 r"\bnot\b[^\n]{0,30}serializ|"
                 r"(?:config(?:uration)?|serializ\w*|snapshot|uv bootstrap|bad paths|upload size|pathspec)\b[^\n]{0,40}"
                 r"(?:error|failed|failure|invalid|missing|not found|not reached|did not match|unreadable|exceeded|too large|mismatch|over \d+)\b|"
                 r"pathspec[^\n]{0,60}did not match|worktree add failed|already checked out|requeue race|cannot lock|lock timeout|lock held|bad paths\b", both): return "tool_error", "swarm"
    if re.search(r"\b(?:service stopped|swarm (?:stop|restart)(?:ped|ed|ing)?|restart(?:ed|ing)? the swarm|stopping the swarm|terminated by (?:the )?(?:swarm|service)|stop requested)\b", both): return "stopped_requeued", "restart"
    if e.startswith("fail ") and not e.startswith("fail rc="): return "tool_error", "swarm"   # exception from run() before the tool ran, not a worker crash
    if e.startswith("fail"): return "crash", "lane"   # a bare non-zero exit is the lane process itself crashing, not swarm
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
    if not (ti or to or rep or cache_read): return None, "unknown", None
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
    """{message_id: [(start, end)]} of one session's tool parts, by the part session index; a tool part without timing keeps its message key with no interval."""
    out = {}
    q = "select message_id, json_extract(data,'$.state.time.start'), json_extract(data,'$.state.time.end') from part where session_id=? and json_extract(data,'$.type')='tool'"
    for mid, a, b in con.execute(q, (sid,)):
        out.setdefault(mid, [])
        if a and b: out[mid].append((a, b))
    return out

def _writes(con, sid):
    """{message_id: [(start, end)]} of one session's text and reasoning parts: the time the model wrote."""
    out = {}
    q = "select message_id, json_extract(data,'$.time.start'), json_extract(data,'$.time.end') from part where session_id=? and json_extract(data,'$.type') in ('text','reasoning')"
    for mid, a, b in con.execute(q, (sid,)):
        if a and b: out.setdefault(mid, []).append((a, b))
    return out

def union_ms(ivs):
    """Length of the union of (start, end) intervals, so overlapping parts are not counted twice."""
    busy, edge = 0, 0
    for a, b in sorted(ivs):
        a = max(a, edge)
        if b > a: busy, edge = busy + b - a, b
    return busy

def messages(db, since_ms, sessions=None, net=True):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    hp = net and con.execute("select 1 from sqlite_master where name='part'").fetchone() is not None
    q = f"select json_extract(data,'$.providerID'), json_extract(data,'$.modelID'), data, session_id, time_created, {'id' if hp else 'NULL'} from message where json_extract(data,'$.role') = 'assistant' and time_created >= ?"
    rs = con.execute(q, (since_ms,)).fetchall() if sessions is None else [r for s in sessions for r in con.execute(q + " and session_id = ?", (since_ms, s)).fetchall()]
    tools, writes = {}, {}
    for prov, model, raw, sid, tc, mid in rs:
        d = json.loads(raw); t, tok = d.get("time") or {}, d.get("tokens") or {}; c, out = tok.get("cache") or {}, (tok.get("output") or 0) + (tok.get("reasoning") or 0)
        total = tok.get("total") or (tok.get("input") or 0) + out + sum(c.get(k) or 0 for k in ("read", "write"))
        done = t.get("completed") and t.get("created"); dur = (t["completed"] - t["created"]) / 1000 if done else 0
        if hp and sid not in tools: tools[sid], writes[sid] = _tools(con, sid), _writes(con, sid)
        gen = net_ms(t["created"], t["completed"], tools[sid].get(mid, ())) / 1000 if done and hp else dur
        wv = writes[sid].get(mid, ()) if hp else ()
        ttft = (min(a for a, _ in wv) - t["created"]) / 1000 if wv and t.get("created") else None
        yield prov or "?", model or "?", {"out": out, "total": total, "dur": dur or None, "gen": gen, "net": bool(hp), "cost": d.get("cost") or 0, "sid": sid, "t": tc,
                                          "tooled": (mid in tools[sid]) if hp else None, "write": union_ms(wv) / 1000, "ttft": ttft}
    con.close()

def gen_stats(ms):
    """(gen_tokens, gen_s, speed_basis) over the same messages; job speed is gen_tokens/gen_s, never wall time."""
    u = [m for m in ms if m["out"] and m["gen"] >= MIN_GEN_S]
    return sum(m["out"] for m in u), sum(m["gen"] for m in u), "msg_net" if u and all(m["net"] for m in u) else "msg_incl_tool" if u else None

def write_stats(ms):
    """(write_tps, ttft_s): output+reasoning tokens over the text/reasoning time of messages with no tool call; ttft_s is the median wait from message created to its first text/reasoning part."""
    u = [m for m in ms if m["tooled"] is False and m["out"] and m["write"] > 0]
    if not u: return None, None
    tt = [m["ttft"] for m in u if m["ttft"] is not None]
    return round(sum(m["out"] for m in u) / sum(m["write"] for m in u), 2), (round(statistics.median(tt), 3) if tt else None)

CODEX_TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")

def _codex_homes():
    """Codex homes to scan: ~/.codex*, plus box job homes under /jobs/*/home/.codex*."""
    bases = [pathlib.Path(HOME)] if HOME != _DEFAULT_HOME else [pathlib.Path.home()]
    out = []
    for b in bases:
        out.append(b)
        try: out += sorted(p for p in b.glob(".codex*") if p.is_dir())
        except OSError: pass
    try:
        for p in pathlib.Path("/jobs").glob("*/home/.codex*"):
            if p.is_dir(): out.append(p)
    except OSError: pass
    seen, homes = set(), []
    for p in out:
        r = str(p.resolve()) if p.exists() else str(p)
        if r not in seen: seen.add(r); homes.append(p)
    return homes

def codex_rollout_files(home=None):
    """rollout-*.jsonl under every codex home's sessions/ (YYYY/MM/DD day dirs, rglob as fallback)."""
    roots = list(home) if isinstance(home, (list, tuple)) else ([pathlib.Path(home)] if home else _codex_homes())
    files = []
    for root in roots:
        s = root / "sessions"
        if not s.is_dir(): continue
        try:
            hit = sorted(s.glob("*/*/*/rollout-*.jsonl"))
            files += hit or sorted(s.rglob("rollout-*.jsonl"))
        except OSError: pass
    return files

def _codex_json_iter(path):
    """Dict lines of a rollout, read lazily so a caller that stops early never parses the rest."""
    try: fh = open(path, errors="replace")
    except OSError: return
    with fh:
        for line in fh:
            s = line.strip()
            if not s.startswith("{"): continue
            try: d = json.loads(s)
            except ValueError: continue
            if isinstance(d, dict): yield d

def _codex_json_lines(path):
    return list(_codex_json_iter(path))

def codex_session_meta(path):
    """The session_meta payload of a rollout: {id, timestamp, cwd, git:{commit_hash,...}} or None."""
    for d in _codex_json_iter(path):
        if d.get("type") == "session_meta" and isinstance(d.get("payload"), dict):
            p = d["payload"]; git = p.get("git") if isinstance(p.get("git"), dict) else {}
            return dict(id=p.get("id"), timestamp=p.get("timestamp"), cwd=p.get("cwd"),
                        git=dict(commit_hash=git.get("commit_hash"), branch=git.get("branch")))
        payload = d.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "session_meta":
            return dict(id=payload.get("id"), timestamp=payload.get("timestamp"), cwd=payload.get("cwd"),
                        git=dict(commit_hash=(payload.get("git") or {}).get("commit_hash") if isinstance(payload.get("git"), dict) else None))
    return None

def _codex_token_usage(d):
    """TokenUsage fields of one dict (serde names), else None."""
    if not isinstance(d, dict) or not any(k in d for k in CODEX_TOKEN_KEYS): return None
    get = lambda k: d.get(k)
    if get("input_tokens") is None and get("total_tokens") is None: return None
    return dict(input_tokens=get("input_tokens"), cached_input_tokens=get("cached_input_tokens"),
                cache_write_input_tokens=get("cache_write_input_tokens"), output_tokens=get("output_tokens"),
                reasoning_output_tokens=get("reasoning_output_tokens"), total_tokens=get("total_tokens"))

def _codex_walk(d, found):
    """Collect every TokenUsage dict reachable in parsed rollout line, tagged by its container key."""
    if isinstance(d, dict):
        for k, v in d.items():
            if k in ("total_token_usage", "last_token_usage", "usage", "turn_token_usage", "thread_token_usage", "token_usage"):
                u = _codex_token_usage(v) if isinstance(v, dict) else None
                if u: found.append((k, u))
            _codex_walk(v, found)
    elif isinstance(d, list):
        for v in d: _codex_walk(v, found)

def codex_rollout_calls(path):
    """Tool call count of one rollout: response items that are tool calls (custom_tool_call, function_call);
    None when the rollout carries no response item, so an empty rollout never reads as zero calls."""
    lines = _codex_json_lines(path)
    items = calls = 0
    for d in lines:
        if d.get("type") != "response_item": continue
        pl = d.get("payload")
        items += 1
        if isinstance(pl, dict) and pl.get("type") in ("custom_tool_call", "function_call"): calls += 1
    return calls if items else None


def codex_rollout_usage(path):
    """(thread_total, records_sum, n_records) token usage of one rollout: the last token_count info.total_token_usage,
    else the sum of token_usage_record usage fields; None when the rollout carries no token usage."""
    lines = _codex_json_lines(path)
    totals, records = [], []
    for d in lines:
        found = []
        _codex_walk(d, found)
        for k, u in found:
            if k == "total_token_usage": totals.append(u)
            elif k == "usage": records.append(u)
    if not totals and not records: return None
    def pick(u):
        return dict(input_tokens=u.get("input_tokens"), cached_input_tokens=u.get("cached_input_tokens"),
                    cache_write_input_tokens=u.get("cache_write_input_tokens"), output_tokens=u.get("output_tokens"),
                    reasoning_output_tokens=u.get("reasoning_output_tokens"), total_tokens=u.get("total_tokens"))
    if totals:
        best = totals[-1]
        return pick(best), None, len(records)
    s = dict(input_tokens=None, cached_input_tokens=None, cache_write_input_tokens=None, output_tokens=None, reasoning_output_tokens=None, total_tokens=None)
    for u in records:
        for kk in CODEX_TOKEN_KEYS:
            v = u.get(kk)
            if v is None: continue
            s[kk] = (s[kk] or 0) + v
    return pick(s) if any(v is not None for v in s.values()) else None, None, len(records)

def codex_usage_vals(u):
    """jobs columns from one codex rollout token usage; fresh = input minus cache reads and cache writes."""
    if not u: return {}
    fresh = None
    if u.get("input_tokens") is not None:
        fresh = max(0, u["input_tokens"] - (u.get("cached_input_tokens") or 0) - (u.get("cache_write_input_tokens") or 0))
    out = {}
    if fresh is not None: out.update(tok_in_fresh=fresh, tokens_in=u["input_tokens"])
    if u.get("cached_input_tokens") is not None: out["tok_cache_read"] = u["cached_input_tokens"]
    if u.get("cache_write_input_tokens") is not None: out["tok_cache_write"] = u["cache_write_input_tokens"]
    if u.get("output_tokens") is not None:
        out.update(tok_output=u["output_tokens"], tokens_out=u["output_tokens"])
    if u.get("reasoning_output_tokens") is not None: out["tok_reasoning"] = u["reasoning_output_tokens"]
    return out or None

def _codex_ts(v):
    try: t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError: return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)

@functools.lru_cache(maxsize=8192)
def _codex_meta_at(path, _mtime_ns, _size, _ctime_ns, _ino):
    return codex_session_meta(path)

def _codex_meta_cached(path):
    """codex_session_meta memoised on (path, mtime, size, ctime, inode): a backfill matches every job against the same rollout files."""
    try: st = os.stat(path)
    except OSError: return None
    return _codex_meta_at(str(path), st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino)

def codex_match_rollout(job, lane, st, en, cwd=None, head=None, homes=None, files=None):
    """The one rollout that certainly belongs to this job: session created inside the job window and, when both are
    known, matching both cwd and the job's base commit as the session's git commit (the commit checked out when the
    session started). None when not certain."""
    files = files if files is not None else codex_rollout_files(home=homes)
    if st is None: return None, "none"
    lo = (st.timestamp() if hasattr(st, "timestamp") else float(st)) - 900
    hi = ((en.timestamp() if hasattr(en, "timestamp") else float(en)) + 900) if en else lo + 86400 * 2
    cands = []
    for f in files:
        meta = _codex_meta_cached(f)
        if not meta: continue
        ts = _codex_ts(meta.get("timestamp"))
        if ts is None: continue
        t = ts.timestamp()
        if not (lo <= t <= hi): continue
        cands.append((f, meta, t))
    if not cands: return None, "none"
    keep = cands
    def same(p):
        if p is None or cwd is None: return False
        try:
            if pathlib.Path(str(p)).resolve() == pathlib.Path(str(cwd)).resolve(): return True
        except OSError:
            if str(p).rstrip("/") == str(cwd).rstrip("/"): return True
        parts = pathlib.PurePath(str(p)).parts
        return bool(job) and any(a == "work" and parts[i + 1] == str(job) for i, a in enumerate(parts[:-1]))
    if head and cwd:
        keep = [c for c in cands if c[1]["git"].get("commit_hash") == head and same(c[1].get("cwd"))]
    elif head:
        keep = [c for c in cands if c[1]["git"].get("commit_hash") == head]
    elif cwd:
        keep = [c for c in cands if same(c[1].get("cwd"))]
    if len(keep) == 1: return keep[0][0], "ok"
    return None, "ambiguous" if len(keep) > 1 else "none"

DEVIN_EDIT_TOOLS = frozenset(("write", "edit", "multiedit", "multi_edit", "patch", "apply_patch", "write_file", "edit_file"))
CODEX_TOTAL_RE = re.compile(r"^tokens used[ \t]*\n?[ \t]*([\d,]+)[ \t]*$", re.M | re.I)

def _devin_cli(home=None):
    """Devin CLI's state directory (sessions.db and transcripts/); HOME is patched by tests."""
    return pathlib.Path(home or HOME) / ".local/share/devin/cli"

@functools.lru_cache(maxsize=4)
def _devin_sessions_at(path, _mtime_ns, _size):
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try: return tuple(con.execute("SELECT id, working_directory, created_at FROM sessions").fetchall())
        finally: con.close()
    except (OSError, sqlite3.Error): return ()

def _devin_sessions(cli=None):
    """(id, working_directory, created_at) rows of Devin's session store; [] when it is absent or unreadable."""
    path = pathlib.Path(cli or _devin_cli()) / "sessions.db"
    try: st = path.stat()
    except OSError: return ()
    return _devin_sessions_at(str(path), st.st_mtime_ns, st.st_size)

def devin_transcript(job, started=None, ended=None, cli=None):
    """The one Devin session transcript whose worktree names this job and whose start fits the job window; else None."""
    cli = pathlib.Path(cli or _devin_cli())
    st = started.timestamp() if hasattr(started, "timestamp") else (float(started) if started is not None else None)
    en = ended.timestamp() if hasattr(ended, "timestamp") else (float(ended) if ended is not None else None)
    hits = []
    for sid, workdir, created in _devin_sessions(cli):
        if not sid or not workdir: continue
        try: name = pathlib.Path(str(workdir)).name
        except (OSError, ValueError): continue
        if name != str(job): continue
        if st is not None and (created is None or not (st - 120 <= float(created) <= (en + 120 if en else st + 86400))): continue
        hits.append((float(created or 0), sid))
    if not hits: return None
    hits.sort(key=lambda h: abs(h[0] - (st or h[0])))   # a job retried in the same window: the session nearest its start
    p = cli / "transcripts" / f"{hits[0][1]}.json"
    return p if p.is_file() else None

@functools.lru_cache(maxsize=4096)
def _devin_transcript_usage_at(path, _mtime_ns, _size):
    try: d = json.loads(pathlib.Path(path).read_text(errors="replace"))
    except (OSError, ValueError): return None
    steps = d.get("steps") if isinstance(d.get("steps"), list) else []
    calls = sum(len(s.get("tool_calls") or []) for s in steps if isinstance(s, dict))
    fm = d.get("final_metrics") if isinstance(d.get("final_metrics"), dict) else {}
    prompt, completion, cached = fm.get("total_prompt_tokens"), fm.get("total_completion_tokens"), fm.get("total_cached_tokens")
    write = None
    if prompt is None and completion is None:
        vals = [s.get("metrics") or {} for s in steps if isinstance(s, dict)]
        if not any(vals): return None
        prompt = sum(int(v.get("prompt_tokens") or 0) for v in vals)
        completion = sum(int(v.get("completion_tokens") or 0) for v in vals)
        cached = sum(int(v.get("cached_tokens") or 0) for v in vals)
        write = sum(int((v.get("extra") or {}).get("cache_creation_input_tokens") or 0) for v in vals)
    if write is None:
        write = sum(int(((s.get("metrics") or {}).get("extra") or {}).get("cache_creation_input_tokens") or 0) for s in steps if isinstance(s, dict))
    prompt, completion, cached, write = (int(x or 0) for x in (prompt, completion, cached, write))
    if not (prompt or completion): return {}
    out = dict(tokens_in=prompt or None, tokens_out=completion or None, tok_output=completion or None,
               tok_in_fresh=max(0, prompt - cached - write) or None,
               tok_cache_read=cached or None, tok_cache_write=write or None)
    if calls: out["tool_calls"] = calls
    return out

def devin_transcript_usage(path):
    """jobs token columns from a Devin ATIF transcript: final_metrics, else the sum of step metrics; None when it has neither."""
    try: st = pathlib.Path(path).stat()
    except OSError: return None
    return _devin_transcript_usage_at(str(path), st.st_mtime_ns, st.st_size)

def devin_job_vals(job, lane, st=None, en=None, cli=None):
    """jobs columns from the Devin transcript matched to this job, with a usage_note when nothing could be recorded."""
    path = devin_transcript(job, st, en, cli=cli)
    if path is None:
        return {"usage_note": "no-data: no Devin session transcript matched this job"}
    vals = devin_transcript_usage(path)
    if vals is None:
        return {"usage_note": "no-data: Devin transcript exposes no token usage"}
    if not vals:
        return {"usage_note": "no-data: Devin transcript exposes no token usage"}
    return vals

def session_edit_ts(job, lane, started=None, ended=None, root=None):
    """First write/edit tool start in the box's opencode export out/<job>.<lane>.session.json that fits the job window; else None."""
    try: d = json.loads((pathlib.Path(root or ROOT) / "out" / f"{job}.{lane}.session.json").read_text(errors="replace"))
    except (OSError, ValueError): return None
    lo = ((started.timestamp() if hasattr(started, "timestamp") else float(started)) - 120) * 1000 if started is not None else None
    hi = ((ended.timestamp() if hasattr(ended, "timestamp") else float(ended)) + 60) * 1000 if ended is not None else None
    times = []
    for m in d.get("messages") or []:
        for part in (m.get("parts") or []) if isinstance(m, dict) else []:
            if not isinstance(part, dict) or part.get("type") != "tool": continue
            tool = str(part.get("tool") or "").lower()
            if tool not in DEVIN_EDIT_TOOLS: continue
            t = ((part.get("state") or {}).get("time") or {}).get("start")
            if not isinstance(t, (int, float)): continue
            if lo is not None and t < lo: continue
            if hi is not None and t > hi: continue
            times.append(float(t))
    return iso(dt.datetime.fromtimestamp(min(times) / 1000, dt.timezone.utc)) if times else None

def codex_log_total(text):
    """Total token count a `codex exec` run log prints (`tokens used`), or None: a total only, never a prompt/completion split."""
    m = CODEX_TOTAL_RE.search(text or "")
    try: return int(m[1].replace(",", "")) if m else None
    except ValueError: return None

def codex_job_vals(job, lane, st=None, en=None, cwd=None, head=None, homes=None, files=None, text=None):
    """jobs columns from the codex rollout matched to this job, with a usage_note when nothing could be recorded."""
    # A box run records no host cwd, so only a shared base commit could tie a host rollout to it, and many jobs share one. A host
    # retry appended to a box log does record a cwd and is matched on it as usual.
    boxed = cwd is None and (text or "").startswith(BOX_LOG_HEADERS)
    path, status = (None, "box") if boxed else codex_match_rollout(job, lane, st, en, cwd=cwd, head=head, homes=homes, files=files)
    if path is None:
        note = ("several rollouts match this codex job; none taken" if status == "ambiguous"
                else "box codex job: its rollout stays on the box" if boxed
                else "no rollout file matched this codex job")
        total = codex_log_total(text)
        if total is not None:
            note += f"; log reports {total} total tokens, no input/output split"
        return {"usage_note": note}
    calls = codex_rollout_calls(path)
    u = codex_rollout_usage(path)
    if not u or not u[0]:
        vals = {}
        if calls is not None: vals["tool_calls"] = calls
        vals["usage_note"] = "no-data: codex rollout exposes no token usage"
        return vals
    vals = codex_usage_vals(u[0]) or {}
    if not vals:
        vals = {}
        if calls is not None: vals["tool_calls"] = calls
        vals["usage_note"] = "no-data: codex rollout exposes no token usage"
        return vals
    if calls is not None: vals["tool_calls"] = calls
    return vals

def usage_note(tool, lane=None, found=None):
    """Explicit unsupported/no-data marker for what a tool's log does not expose, and the estimated marker for brief/answer-byte token estimates; None when nothing is known missing."""
    adapter = tools.of(tool)
    if not adapter.log_usage: return None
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
    if adapter.log_exposes and f.get("tool_calls") is None and not measured: return f"unsupported: {label} log exposes {adapter.log_exposes} only; no {','.join(missing)}"
    if len(missing) == 3: return f"no-data: {label} log exposes no tokens/tps/tool_calls"
    return f"unsupported: {label} log exposes only some usage; no {','.join(missing)}"

def tool_log_vals(tool, text, lane=None):
    """jobs columns (and usage_note) from what a tool's log actually exposes; absent fields stay None, never zero-looking."""
    adapter = tools.of(tool)
    if not adapter.log_usage: return {}
    out = adapter.usage(text); extra = out.pop("note", "")
    if out.get("cost_usd"): out["cost_source"] = "reported"
    else: out.pop("cost_usd", None)
    out["usage_note"] = usage_note(tool, lane, out)
    if extra: out["usage_note"] = f"{out['usage_note'] or ''}; {extra}".lstrip("; ")
    return out
