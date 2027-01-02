"""Quota, pool and start rules for the runner: whether a lane may start a job now, given its plan
quota, pool siblings, holds, boosts and money state. Owns the runner's shared state (R, LANES, cap,
active, paused, starts, METER*, lock, ...); the runner reads and writes it only as pools.NAME. The runner
module itself (routing, feed, its callbacks and paths) arrives through configure(), never imported."""
import logging
import base64, hashlib, json, math, os, pathlib, re, threading, time, urllib.request

from swarm.core import config as _config, quota as _quota, secrets as _secrets, settings, tools
from swarm.core.paths import json_save
from swarm.core.config import _tier_entries

_run = None   # the runner module, set by configure: this module may not import it

# Runner state, owned here.
R, LANES, cap, active = {}, {}, {}, {}
paused, starts, METER, METER_RESET = {}, {}, {}, {}
look_after, gated, lane_stops = {}, {}, {}
conc_backoff, hold_causes, backoff, held_at = {}, {}, {}, {}
BAL, PAID, METER_TRIED = {}, {}, {}
STOPPING = [False]
meter = [0.0, True, 0.0, 0.0]
lock = threading.RLock()

_used = {}   # lane -> (read at, answer): used_up() caches for _run.USED_TTL s
_PASS = threading.local()   # active claim pass: {key: answer}, set only inside claim_pass()

class claim_pass:
    """One claim pass. Only the cheap, stamp-keyed `paid_halted` answer is shared across the lanes/briefs the pass
    asks instead of re-reading PAID_STOP.json per ask under start_lock. Host load, drain state, plan availability and
    box guards are live host inputs read on every ask, so slot_cap, pool_yield(+targets) and wants_slot are not
    memoised for the pass: a host change mid-pass answers as a fresh check does."""
    def __enter__(self):
        self._own = getattr(_PASS, "d", None) is None
        if self._own: _PASS.d = {}
        return self
    def __exit__(self, *exc):
        if self._own: _PASS.d = None
        return False

def _pass_d():
    return getattr(_PASS, "d", None)

def _memo(key, fn, *a):
    d = _pass_d()
    if d is None: return fn(*a)
    if key in d: return d[key]
    v = fn(*a); d[key] = v; return v

def _paid_stamp():
    try:
        st = os.stat(_run.ROOT / "PAID_STOP.json")
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None

_PAUSES = "pauses.json"
BOX_LIMIT_S = 3600
FREE_LIMIT = re.compile(r"free usage limit reached|FreeUsageLimit", re.I)
_GO_WINS = _quota.GO_WINS
_RATE_429 = re.compile(r"\b429\b|too many requests", re.I)
_NUM = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
BOOST_ERR = re.compile(r"model[ _-]?(?:error|unavailable|not found|failed)|server error|(?:http|status|error|code|provider|upstream|gateway)[^\n]{0,20}(?<!\d)5\d\d(?!\d)|(?<!\d)5\d\d(?!\d)[^\n]{0,20}(?:error|unavailable|server|gateway|upstream|overloaded)|overloaded|Service Unavailable|model_call_unavailable|model_reply_empty|Upstream request failed|Endpoint is unavailable", re.I)

def _lane_name_of(L):
    for k, v in R["lanes"].items():
        if v is L or (L.get("gateway") and v.get("gateway") == L.get("gateway")): return k
    return L.get("gateway")

def pooled(lane):
    return "pool" in R["lanes"].get(lane, {})

_keys = {}   # key file -> (mtime, key): scrub() asks for every lane's key on every status cell
_PROV = {}   # tune_state.json -> (stat key, learned provider_max_concurrency per lane)
def _learned_provider_limits():
    path = pathlib.Path(_run.ROOT) / "tune_state.json"
    try: st = path.stat()
    except OSError: return {}
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _PROV.get("key") != key:
        try: d = json.loads(path.read_text())
        except (OSError, ValueError): d = {}
        lim = {}
        for lane, e in (d.get("cap_mult") or {}).items():
            n = e.get("provider_max_concurrency") if isinstance(e, dict) else None
            if isinstance(n, int) and not isinstance(n, bool) and n > 0: lim[lane] = n
        _PROV["key"], _PROV["lim"] = key, lim
    return _PROV.get("lim", {})
def provider_limit(lane):
    """A lane's hard provider concurrency limit: its config key and the limit learned from its 429s, whichever is lower."""
    vals = [v for v in ((R["lanes"].get(lane) or {}).get("provider_max_concurrency"), _learned_provider_limits().get(lane))
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0]
    return int(min(vals)) if vals else None
def api_key(path=None):
    path = path or str(_config.site_path("opencode_key"))
    m = os.stat(path).st_mtime_ns
    if path not in _keys or _keys[path][0] != m: _keys[path] = (m, _run.secret_value(pathlib.Path(path).read_text()))
    return _keys[path][1]

def clean_env():
    return dict(os.environ, XDG_CONFIG_HOME=str(_run.ROOT / "clean"), OPENCODE_API_KEY=api_key(),
                OPENCODE_DISABLE_CLAUDE_CODE="1", OPENCODE_DISABLE_CLAUDE_CODE_PROMPT="1")

def gateway_conf():
    """(address, key file) of the user's own proxy, for the lanes with via_gateway."""
    url, key = settings.get("gateway.url", R), settings.path("gateway.key_file", R)
    if not url or not key: raise RuntimeError("a lane has via_gateway: set gateway.url and gateway.key_file")
    return url, str(key)

def pool_key(L):
    if L.get("via_gateway") and not L.get("native"):   # the proxy holds the upstream key; opencode gets only the local gateway master key
        return api_key(gateway_conf()[1])
    return api_key(os.path.expanduser(L["key"]))

def offload_key(lane):
    L = R["lanes"].get(lane, {})
    return bool(settings.lane(L, "offload_key") and not L.get("via_gateway"))

def key_forms(lanes=None):
    keys = []
    try: keys.append(api_key())
    except Exception as exc: logging.getLogger(__name__).debug("api key read failed: %s", type(exc).__name__)
    for n in R["lanes"] if lanes is None else lanes:
        if "key" in (L := R["lanes"].get(n, {})):
            try: keys.append(pool_key(L))
            except Exception as exc: logging.getLogger(__name__).debug("pool key read failed: %s", type(exc).__name__)
    keys += _secrets.dir_values()   # every key file in the secrets dir, not only the ones a lane names
    keys = [k for k in dict.fromkeys(keys) if k and len(k) > 11]   # a placeholder key ("local") is a plain word, not a secret
    return keys + [base64.b64encode(k.encode()).decode().rstrip("=") for k in keys]

def scrub(text):
    for k in key_forms():
        if k in text: text = text.replace(k, "***")
    from swarm.core.privacy import PEM_BLOCK
    text = PEM_BLOCK.sub("***", text)
    for name, rx in _run.routing.PRIVACY_MARKERS:   # any other key a job printed; key-assign is left out, it matches ordinary code
        if name in ("key-token", "jwt"): text = rx.sub("***", text)
    return text

ZDR_HEADER, ZDR_ENV = "x-cmd-zdr", "CMD_ZDR"   # Command Code zero-data-retention header + the CLI's env flag
ZDR_NO_PROVIDERS = re.compile(r"cmd_zdr_no_providers|\b422\b[^\n]{0,100}\bzdr\b|\bzdr\b[^\n]{0,100}\b422\b", re.I)

def zdr_lane(L):
    if L.get("zdr") is True: return True
    if L.get("zdr") is False: return False
    return "commandcode" in str(L.get("base_url") or "").lower()

def zdr_guard(L):
    if not zdr_lane(L): return
    if "key" not in L:
        raise RuntimeError(f"ZDR lane {L.get('model')} has no key: no inline provider to carry {ZDR_HEADER}")
    if L.get("via_gateway") or L.get("native"):
        raise RuntimeError(f"ZDR lane {L.get('model')} cannot set {ZDR_HEADER}: provider path carries no headers")

def zdr_headers(L):
    zdr_guard(L)
    return {ZDR_HEADER: "1"} if zdr_lane(L) else {}

def zdr_env(L):
    zdr_guard(L)
    return {ZDR_ENV: "1"} if zdr_lane(L) else {}

RETRY_TAIL = re.compile(r"(-cont|-retry|-rq\d*|-again\d*|-r\d+)+$")


def fw_lane(L):
    """True for the Fireworks lane itself: its requests reach api.fireworks.ai straight from opencode.
    A lane through the local gateway or a native provider path carries no provider headers upstream."""
    if L.get("via_gateway") or L.get("native"): return False
    if "api.fireworks.ai" in str(L.get("base_url") or ""): return True
    m = str(L.get("model") or "")
    return L.get("gateway") == "fireworks" or m.split("/", 1)[0] == "fireworks"


def fw_session_id(tid):
    """The job's stable session id: one job, one conversation, retries and continuations of it keep it."""
    t = str(tid or "").strip()
    return RETRY_TAIL.sub("", t) or t

ZDR_ERROR = re.compile(r"(?:\berror(?:\.error)?\s*[=:]|level=ERROR\b|AI_APICallError|providerID=|\bHTTP 422\b|\bstatus(?:[ _]?code)?\W{0,8}422\b|\binvalid\b)", re.I)

def zdr_refused(log_name):
    """True only for a provider error line refusing ZDR, not source or prose in the job log that quotes the error text."""
    try: text = (_run.OUT / log_name).read_text(errors="replace")
    except (OSError, TypeError): return False
    return any(ZDR_NO_PROVIDERS.search(line) and ZDR_ERROR.search(line) for line in text.splitlines())

def lane_row(L):
    """What LANES holds of a lane: the model when its tool runs any model, the gateway, public briefs only, the cap."""
    return L["model"] if tools.of(L).any_model else None, L["gateway"], L["privacy"] != "any", L["cap"]

def configure(run_module=None):
    """Wire the runner module and load its config into R; called once by the runner."""
    global _run
    if run_module is not None:
        _run = run_module
        R.clear(); R.update(run_module.load())
        LANES.clear(); LANES.update({k: lane_row(l) for k, l in R["lanes"].items()})
        cap.clear(); cap.update({k: v[3] for k, v in LANES.items()})
        active.clear(); active.update(dict.fromkeys(LANES, 0))

def _prefixed_model(L, model):
    """A model id with the lane provider prefix (never doubled)."""
    model = str(model); pid = (L.get("model") or "").split("/", 1)[0]
    return model if not pid or model.startswith(pid + "/") else f"{pid}/{model}"

def boost_model(L):
    """The lane's boost model id with the lane provider prefix (normalised, never doubled)."""
    b = L.get("boost")
    return _prefixed_model(L, b["model"]) if isinstance(b, dict) and b.get("model") else None

def _tier_model(L, m):
    """Full provider-prefixed model id for a tier entry: its own model, else the lane's model; provider prefix when omitted."""
    return _prefixed_model(L, m if m else L.get("model") or "")

def task_priority(task):
    """The brief's integer priority (default 5): priority:/pri: header or opts."""
    opts = task.get("opts") or {}
    v = opts.get("priority", opts.get("pri", _run.DEFAULT_PRIORITY))
    try: return int(v)
    except (TypeError, ValueError): return _run.DEFAULT_PRIORITY

def tier_plan(L, task):
    """Ordered tier attempts for an opencode lane from its `tiers` config, else [].
    Config: {"priority": N, "high": {...}, "normal": [{...}, ...]} (high/standard and normal/default are accepted).
    An attempt is {"model": id, "body": {request fields}, "fallback_on_429": bool}: pri >= priority uses high; else normal in order."""
    t = L.get("tiers")
    opts = task.get("opts") or {}
    if not isinstance(t, dict) or (boost_of(L) and not opts.get("model") and not opts.get("speed")): return []   # a timed boost beats the price tiers
    try: cutoff = int(t.get("priority", t.get("min_priority", _run.DEFAULT_PRIORITY)))
    except (TypeError, ValueError): cutoff = _run.DEFAULT_PRIORITY
    raw = (t.get("high", t.get("standard"))) if task_priority(task) >= cutoff else t.get("normal", t.get("default"))
    if isinstance(raw, dict): raw = [raw]
    out = []
    for a in raw or []:
        if isinstance(a, str): a = {"model": a}
        if not isinstance(a, dict): continue
        fo = a.get("fallback_on_429", a.get("fallback_on"))
        fb = bool(fo) if not isinstance(fo, (list, tuple)) else any(str(x) == "429" for x in fo)
        out.append({"model": _tier_model(L, a.get("model")), "body": dict(a.get("body") or {}), "fallback_on_429": fb})
    return out

def is_429(text):
    """True when provider text names HTTP 429 / too many requests: the caller may fall back to the next tier attempt."""
    return bool(_RATE_429.search(text or ""))

def pool_models(L):
    """Every full model id a pool lane may run: its model, its models list, each <speed>_model, boost and configured tier models."""
    return list(dict.fromkeys([L["model"], *L.get("models", []), *(L[k] for k in L if k.endswith("_model")), *([m] if (m := boost_model(L)) else []),
                               *(_tier_model(L, a if isinstance(a, str) else a.get("model")) for a in _tier_entries(L))]))

def boost_of(L, now=None):
    """The lane's active timed boost {model, until (epoch s or ISO UTC), cap?}, else None. Expiry is judged here, so a boost ends on its own."""
    b = L.get("boost")
    if not isinstance(b, dict) or not b.get("model"): return None
    u = b.get("until", 0)
    if isinstance(u, str):
        u = _quota._ts(u, 0) or 0
    return {**b, "model": boost_model(L)} if (now or time.time()) < u else None

def pool_model(L, opts):
    """(model, variant) an opencode lane runs: the brief's model: when the lane lists it; speed: picks <speed>_model and <speed>_variant."""
    sp = opts.get("speed", "")
    if (b := boost_of(L)) and not opts.get("model") and not sp: return b["model"], opts.get("variant") or b.get("variant") or L.get("variant")
    if f"{sp}_model" in L: return L[f"{sp}_model"], opts.get("variant") or L.get(f"{sp}_variant")
    m = opts.get("model") if opts.get("model") in pool_models(L) else L["model"]
    return m, opts.get("variant") or L.get("variant")

def boost_failure(lane, model, state, log):
    """Clear a lane's active boost after 3 consecutive model/server-error failures on that boosted model."""
    L = R["lanes"].get(lane, {}); b = boost_of(L) if not STOPPING[0] else None
    if not b or model != b["model"]: return
    key = f"{lane}:{b['model']}"; p = _run.ROOT / "boost_fails.json"
    try: d = json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError): d = {}
    try: tail = (_run.OUT / log).read_text(errors="replace")[-2000:]
    except OSError: tail = ""
    n = int(d.get(key, 0)) + 1 if (state == "outage" or state.startswith("fail rc=")) and BOOST_ERR.search(tail) else 0
    if n >= 3:
        def mut(r):   # remember the window and cap, so the next meter read of the same window does not switch it back on
            old = (r.get("lanes", {}).get(lane) or {}).pop("boost", None)
            if old: r["lanes"][lane]["boost_cleared"] = {k: old[k] for k in ("until", "cap") if k in old}
        _run.save_routing(mut)
        L.pop("boost", None); _run.note(lane, "-", "Ultra Fast boost cleared", f"{n} consecutive model/server errors"); n = 0
    d[key] = n
    try: json_save(p, d, indent=None, sort_keys=False)
    except OSError: pass

# Every opencode job, host or box: tool output past 16 kB goes to a file the job can read (the default 50 kB is re-sent on every later step).
JOB_CONFIG = {"permission": {"websearch": "allow"}, "tool_output": {"max_bytes": 16000}, "instructions": ["CLAUDE.md"]}


def _ancestor_chain(root, cwd=None):
    """Directories from the job's cwd up to the repo root, inclusive of both."""
    root = pathlib.Path(root).resolve(); d = pathlib.Path(cwd or root).resolve(); dirs = []
    while True:
        dirs.append(d)
        if d == root: break
        if root not in d.parents: break
        d = d.parent
    if root not in dirs: dirs.append(root)
    return dirs


def identical_pair_dirs(root, cwd=None):
    """Ancestor dirs whose CLAUDE.md and AGENTS.md are byte-identical: opencode discovers AGENTS.md and the job config's
    relative CLAUDE.md entry loads the same text again beside it, ~2.3k tokens every step."""
    out = []
    for d in _ancestor_chain(root, cwd):
        try:
            cl, ag = d / "CLAUDE.md", d / "AGENTS.md"
            if cl.is_file() and ag.is_file() and cl.read_bytes() == ag.read_bytes(): out.append(d)
        except OSError: pass
    return out


def claude_entries_without_identical(root, cwd=None):
    """None when no identical pair sits in the job's ancestor chain: keep today's relative CLAUDE.md entry unchanged.
    Otherwise absolute instructions entries for every chain CLAUDE.md except the identical-pair ones, so an identical pair
    loads once through its AGENTS.md while a pair with any different text keeps both files (nothing hidden)."""
    identical = set(identical_pair_dirs(root, cwd))
    if not identical: return None
    entries = []
    for d in _ancestor_chain(root, cwd):
        cl = d / "CLAUDE.md"
        if not cl.is_file() or d in identical: continue
        entries.append(str(cl))
    return entries


def pair_drop_all(root, cwd=None):
    """True when every CLAUDE.md on the job's ancestor chain sits in a byte-identical pair, so the relative entry can be dropped
    outright (no paths a box cannot see): the pair then loads once through its AGENTS.md. A standalone CLAUDE.md or a differing
    pair anywhere on the chain keeps the entry."""
    chain = _ancestor_chain(root, cwd)
    identical = set(identical_pair_dirs(root, cwd))
    for d in chain:
        cl = d / "CLAUDE.md"
        if cl.is_file() and d not in identical: return False
    return any(cl.is_file() for d in chain)
CODEMODE_BATCH = "Every call is a full model turn; batch everything a decision needs into one script."
CODEMODE_EXPERIMENTAL = {"full_codemode": True, "codemode_repl": True, "codemode_shell_timeout": True}
SPOTLIGHT_PLUGIN = pathlib.Path(__file__).resolve().parent / "spotlight.js"   # the OpenCode 1.x plugin, shipped with the swarm package

def codemode_arm(L, tid, box=False, jtype=None):
    """{"bin", "batch"} when a host job id lands in the lane's codemode share (lanes.<name>.codemode), else None; 0/absent is off, boxes never use it, the hash salt is independent of the frames split.
    Optional types filters the job types (build|review|scan|plan) the canary may pick; absent = all types, a type outside the list never lands in the arm."""
    cm = L.get("codemode") if isinstance(L, dict) and not box else None
    if not isinstance(cm, dict): return None
    binp, share = str(cm.get("bin") or "").strip(), cm.get("share")
    if not binp or isinstance(share, bool) or not isinstance(share, (int, float)) or share <= 0: return None
    types = cm.get("types")
    if types is not None and jtype not in types: return None
    if share < 1:
        t = re.sub(r"(-cont|-retry|-rq)+$", "", str(tid or ""))
        if int(hashlib.md5((t + ":codemode").encode()).hexdigest()[:8], 16) / 0xFFFFFFFF >= share: return None
    return {"bin": binp, "batch": CODEMODE_BATCH}


def spotlight_arm(L, tid, repo, jtype=None, box=False):
    """True when a host job lands in the lane's spotlight share (lanes.<name>.spotlight), else None; boxes never, an unknown repo is never in (fail closed),
    types optional filters build|review|scan|plan (absent = all types), md5(task id + ":spotlight") decides the share."""
    sp = L.get("spotlight") if isinstance(L, dict) and not box else None
    if not isinstance(sp, dict): return None
    share, repos = sp.get("share"), sp.get("repos")
    if isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 <= share <= 1: return None
    if not isinstance(repos, list) or repo not in repos: return None
    types = sp.get("types")
    if types is not None and jtype not in types: return None
    if share <= 0: return None
    if share < 1:
        t = str(tid or "")
        if int(hashlib.md5((t + ":spotlight").encode()).hexdigest()[:8], 16) / 0xFFFFFFFF >= share: return None
    return True

def model_limit(L):
    """The lane's optional OpenCode model limit {context, output} (both positive ints), else None; absent is off so existing custom models keep OpenCode's zero limit."""
    lim = L.get("limit")
    if not isinstance(lim, dict): return None
    vals = [lim.get(k) for k in ("context", "output")]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0 for v in vals): return None
    return {k: int(v) for k, v in zip(("context", "output"), vals)}


def model_options(L):
    """Options for an opencode model entry: the lane's options, plus a lane effort variant as reasoningEffort on a custom openai-compatible provider (which ignores --variant); native providers use other fields."""
    o = dict(L.get("options") or {})
    v = L.get("variant")
    if L.get("base_url") and not L.get("native") and "reasoningEffort" not in o and v in ("minimal", "low", "medium", "high", "xhigh", "max"):
        o["reasoningEffort"] = v
    return o

def pool_config(L, codemode=False, tid=None):
    """Inline opencode config: JOB_CONFIG, plus for a keyed lane its provider at its base_url (the local gateway when gateway: true) with its models; the key is read from OPENCODE_POOL_KEY, never written here. A ZDR lane also carries the zero-retention header. A lane `limit` {context, output} adds OpenCode's model limit so auto-compaction can fire; absent it is off. codemode adds only the OpenCode 2 Code Mode flags. tid pins a Fireworks lane's requests to one replica per job (x-session-affinity), so its prompt cache stops being re-sent uncached."""
    pid = L["model"].split("/", 1)[0]
    lim, mo = model_limit(L), model_options(L)
    def entry():
        e = {"options": dict(mo)} if mo else {}
        if lim: e["limit"] = dict(lim)
        return e
    models = {(m.split("/", 1)[1] if "/" in m else m): entry() for m in pool_models(L)}
    if "base_url" not in L: cfg = {**JOB_CONFIG, "provider": {pid: {"models": models}}} if (mo or lim) else dict(JOB_CONFIG)
    else:
        base = _run.gateway_conf()[0] if L.get("via_gateway") and not L.get("native") else L["base_url"]
        headers = dict(_run.zdr_headers(L)) if _run.zdr_lane(L) else {}
        if tid is not None and fw_lane(L): headers["x-session-affinity"] = fw_session_id(tid)
        options = {"baseURL": base, "apiKey": "{env:OPENCODE_POOL_KEY}"}
        if headers: options["headers"] = headers
        prov = {"npm": "@ai-sdk/openai-compatible", "name": pid, "options": options, "models": models}
        if L.get("native"): prov["npm"] = "@ai-sdk/anthropic"   # native Messages path (anthropic_lane.py): caching and effort survive
        cfg = {**JOB_CONFIG, "enabled_providers": [pid], "small_model": L["model"], "provider": {pid: prov}}
    if codemode: cfg["experimental"] = dict(CODEMODE_EXPERIMENTAL); cfg["websearch"] = {"provider": "exa"}
    return cfg
def pool_env(L, codemode=False, tid=None):
    """Env additions of an opencode lane: its config, and for a keyed pool lane the key (plus the ZDR flag when the lane requires it)."""
    config = {"OPENCODE_CONFIG_CONTENT": json.dumps(pool_config(L, codemode, tid))}
    return {"OPENCODE_POOL_KEY": _run.pool_key(L), **config, **_run.zdr_env(L)} if "key" in L else config


def pool_env_attempt(L, ta=None, codemode=False, tid=None):
    """pool_env plus the attempt's request body (e.g. a service tier) on that model's opencode config entry."""
    env = pool_env(L, codemode, tid)
    if ta and ta.get("body") and "key" in L:
        try:
            cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            pid = (L.get("model") or "").split("/", 1)[0]
            mid = ta["model"].split("/", 1)[1] if "/" in ta["model"] else ta["model"]
            models = cfg.setdefault("provider", {}).setdefault(pid, {}).setdefault("models", {})
            mcfg = dict(models.get(mid) or {})
            mcfg["body"] = {**(mcfg.get("body") or {}), **ta["body"]}
            models[mid] = mcfg
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
        except (ValueError, KeyError, TypeError, AttributeError): pass
    return env

def pool_hold(L, text):
    """Quota hold for a pool lane: the reset the error text names, else its next scheduled reset; None = the doubling backoff.
    A concurrency-limit error is concurrency, never quota: a short backoff, about 60 s doubling to a few minutes."""
    if _run.CONCURRENCY.search(text):
        key = L.get("gateway") or ""
        now = time.time()
        if now < paused.get(key, 0): return paused[key]
        b = conc_backoff.get(key) or 60
        conc_backoff[key] = min(300, b * 2)
        return now + b
    rs = _run.reset_s(text)
    if rs is not None: return time.time() + rs + 10
    return _run.routing.reset_window(L["reset"], time.time())[1] if L.get("reset") else None

def free_reset(text, now=None):
    """When a free usage limit lifts: the reset the error names, else the next 00:00 UTC (the provider counts free calls per UTC day)."""
    now = time.time() if now is None else now
    rs = _run.reset_s(text or "")
    return now + rs + 10 if rs is not None else (now // 86400 + 1) * 86400 + 60

def box_key(lane, box="ssh"):
    return f"{lane}:{box}"

def box_limited(lane, box="ssh", now=None):
    """True while this lane is on cooldown from the named box (free-usage limit on the SSH box)."""
    return paused.get(box_key(lane, box), 0) > (time.time() if now is None else now)

def limit_box(lane, box="ssh", cooldown=None):
    """Mark (lane, box) limited for a cooldown in the existing pause store; other lanes are untouched."""
    key = box_key(lane, box)
    paused[key] = max(paused.get(key, 0), time.time() + (BOX_LIMIT_S if cooldown is None else cooldown))
    hold_causes[key] = "box-free-limit"
    save_pauses()

def save_pauses():
    """Pool gateways' and lanes' holds and window counts to pauses.json: a restart does not unpause a held gateway or lane."""
    gws = {l["gateway"] for l in R["lanes"].values() if l.get("gateway")}
    keys_ok = gws | set(R["lanes"]) | {box_key(n, b) for n in R["lanes"] for b in ("ssh", "agent37")}
    with lock:
        now = time.time()
        held = {g: t for g, t in paused.items() if g in keys_ok and t > now}
        json_save(_run.ROOT / _PAUSES, {"holds": held, "starts": starts, "causes": {g: hold_causes.get(g, "provider") for g in held}}, indent=None, sort_keys=False)

def lane_hold_until(lane):
    """Latest hold epoch for a lane: its own lane hold or its provider/gateway hold."""
    return _run.routing.hold_until(paused, lane, R["lanes"].get(lane, {}))

BALANCE_CAUSES = ("credit", "balance-lane")

def balance_held(lane, now=None):
    """True while a credit/empty-balance hold is active for this lane or its gateway; a live probe never lifts it."""
    now = time.time() if now is None else now
    gw = (R["lanes"].get(lane) or {}).get("gateway")
    return any(k and hold_causes.get(k) in BALANCE_CAUSES and paused.get(k, 0) > now for k in (lane, gw))

LIMIT_CAUSES = ("free-limit", "concurrency", "quota", "rate", "credit", "balance-lane")   # holds a provider's 429/402 answer set: a live answer never lifts them early

def limit_held(lane, now=None):
    """True while a 429/402 hold on this lane or its gateway stands; a probe that answers does not end it."""
    now = time.time() if now is None else now
    gw = (R["lanes"].get(lane) or {}).get("gateway")
    return any(k and paused.get(k, 0) > now and hold_causes.get(k) in LIMIT_CAUSES for k in (lane, gw))

def hold_active(lane, now=None):
    """True when a hold blocks this lane now: a balance/credit, free-limit or 429 hold always holds until it expires, other holds yield to a live answer."""
    now = time.time() if now is None else now
    return balance_held(lane, now) or (lane_hold_until(lane) > now and (limit_held(lane, now) or not _run.live_ok(lane)))

def load_pauses():
    try: d = json.loads((_run.ROOT / _PAUSES).read_text())
    except (OSError, ValueError): return
    now = time.time()
    causes = d.get("causes") if isinstance(d.get("causes"), dict) else {}
    paid_by_gw, free_gws = {}, set()
    for n, l in R["lanes"].items():
        g = l.get("gateway")
        if not g: continue
        if _run.routing.lane_is_paid(l, n): paid_by_gw.setdefault(g, []).append(n)
        elif _run.routing.is_free_lane(l, n): free_gws.add(g)
    shared_gws = {g for g in paid_by_gw if g in free_gws}
    raw = d.get("holds") if isinstance(d.get("holds"), dict) else {}
    held, kept_causes = {}, {}
    def keep(k, t, cause=None):
        held[k] = max(held.get(k, 0), t)
        if cause: kept_causes[k] = cause
        elif k not in kept_causes: kept_causes[k] = "provider"
    for g, t in raw.items():
        if not isinstance(t, (int, float)) or t <= now: continue
        cause = causes.get(g)
        if cause is None and g in shared_gws:   # legacy provider balance hold on a shared gateway: migrate it to the paid lanes only
            for n in paid_by_gw[g]: keep(n, t, causes.get(n) or "balance-lane")
            continue
        keep(g, t, cause)
    for k, t in held.items():
        paused[k] = t
        hold_causes[k] = kept_causes.get(k, "provider")
    starts.update(d.get("starts", {}))
    if held != raw or kept_causes != causes:   # persist the cleaned holds, not only the in-memory dropped view
        try:
            cleaned = dict(d); cleaned.update(holds=held, starts=d.get("starts", {}), causes=kept_causes)
            json_save(_run.ROOT / _PAUSES, cleaned, indent=None, sort_keys=False)
        except OSError: pass

def vercel_used(gw, body, L=None):
    """Vercel /v1/credits (string numbers) per the REST docs: balance USD, token_pass {remaining USD, resets_at, window {limit, used, started_at, resets_at}}, total_used USD.
    granted is NOT a response field: the pass share needs the monthly grant (an explicit granted, else the 5 h window limit is 20% of it, else plan_usd), never remaining/1."""
    tp = body.get("token_pass") or {}; w = tp.get("window") or {}
    used = {}
    try:
        lim = float(w.get("limit") or 0)
        if lim > 0: used["window5h"] = float(w.get("used", 0)) / lim
    except (TypeError, ValueError): pass
    rem = tp.get("remaining"); grant = None
    if tp.get("granted") is not None:
        try: grant = float(tp["granted"])
        except (TypeError, ValueError): pass
    if grant is None:
        try:
            if float(w.get("limit") or 0) > 0: grant = float(w["limit"]) / 0.2
        except (TypeError, ValueError): pass
    if grant is None:
        try:
            if L and float(L.get("plan_usd") or 0) > 0: grant = float(L["plan_usd"])
        except (TypeError, ValueError): pass
    try:
        if rem is not None and grant: used["pass"] = 1 - float(rem) / grant
    except (TypeError, ValueError): pass
    if body.get("balance") is not None: BAL[gw] = float(body["balance"])
    try:
        spent = (grant - float(rem)) if (grant and rem is not None) else None
        paid = float(body.get("total_used", 0) or 0) - spent if spent is not None else None
    except (TypeError, ValueError): paid = None
    if paid is not None and paid > 0.01 and PAID.get(gw) != round(paid, 2): PAID[gw] = round(paid, 2); _run.note(gw, "-", f"vercel paid credits spent {paid:.2f} USD beyond the pass")
    return used

def _body_reset(body, now):
    """Earliest provider reset epoch found in a usage body (resetsAt/reset/reset_at/resets), None when it gives none."""
    found = []
    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if str(k).lower() in ("resetsat", "reset_at", "resets_at", "resets", "reset", "renewal"):
                    try:
                        ts = _run.routing._ts(v, now, True)
                    except Exception:
                        ts = None
                    if ts: found.append(ts)
                else:
                    walk(v)
        elif isinstance(x, list):
            for y in x: walk(y)
    walk(body)
    return min(found) if found else None

_quota_rows = {}   # (root, lane, window, routing version) -> lane_quota row: one per lane per quota window

def _quota_row(lane, now=None):
    """This lane's lane_quota decision row at now, or None when the reading itself is malformed."""
    t = time.time() if now is None else now
    L = (R.get("lanes") or {}).get(lane)
    key = (str(_run.ROOT), lane, int(t // 10), repr(L),
           repr((R.get("quota_target"), R.get("target_pct"), R.get("fair"), R.get("fair_share"), R.get("quota"))))
    hit = _quota_rows.get(key)
    if hit is not None:
        at = hit.get("at") if isinstance(hit, dict) else None
        if at is None or t - at <= 10: return hit   # a reading older than 10 s is never reused after its row moved
    try: q = _run.routing.lane_quota(R, lane, _run.ROOT, t)
    except Exception: q = None
    if len(_quota_rows) > 2000: _quota_rows.clear()
    _quota_rows[key] = q
    return q


def plan_used(lane, now=None):
    """Used fraction of the lane's tightest valid window: its live meter (polled at its cadence) and every other reading. None when neither has one."""
    L = R["lanes"].get(lane, {})
    seen = [meter_frac(L, lane) if L.get("meter_url") else None]   # first: the poll also writes the row lane_quota reads
    try:
        q = _quota_row(lane, now)
        if q: seen.append(q["meter_used"])
    except Exception as exc: logging.getLogger(__name__).debug("quota row read failed: %s", type(exc).__name__)
    return max((float(x) for x in seen if x is not None), default=None)

def quota_ratio(lane, now=None):
    """used / target for choosing among pool lanes (flat plans converge). A lane with no reading is ranked by its own
    starts against budget_jobs, so it is not taken for an unused one. Runs on every pick: no meter poll, never raises."""
    try:
        q = _quota_row(lane, now)
        return (q["ratio"] if q["ratio"] is not None else starts_used(lane) / (q["target"] or 1.0)) if q else 0.0
    except Exception:
        return 0.0

def over_quota_target(lane, now=None):
    """True only from a real meter reading: the lane's binding window is already above its quota target (a share ceiling)."""
    try:
        q = _quota_row(lane, now)
        return bool(q and q.get("used") is not None and q.get("used") > (q.get("target") or 0) + 1e-9)
    except Exception:
        return False

def operator_read_at(lane):
    """When the operator last set or reset this lane's meter (swarm meter LANE ...), 0 when never."""
    rec = _run.routing.read_meter_state(_run.ROOT).get(lane)
    try: return float(rec["at"]) if rec["source"] in ("operator", "reset") else 0
    except (TypeError, KeyError, ValueError): return 0

def meter_frac(L, name=None):
    """Tightest window of the lane's usage meter as a fraction. A reading is kept until its window resets and re-read at the lane's cadence; a stale/failed read never blocks."""
    gw = L["gateway"]; now = time.time(); at, frac = METER.get(gw, (0, None))
    wins = _run.routing.lane_windows(name or "", L)
    cadence = _run.routing.recheck_s(wins)
    reset = METER_RESET.get(gw, 0)
    if reset and now >= reset:   # the window reset: clear the old block, read afresh
        METER.pop(gw, None); METER_RESET.pop(gw, None); at, frac, reset = 0, None, 0
    op_at = operator_read_at(name); forced = False
    if at and at < op_at <= now:   # the operator reset or set this meter since: ask the provider again (a future at waits until then)
        METER.pop(gw, None); METER_RESET.pop(gw, None); METER_TRIED.pop(gw, None); at, frac, reset, forced = 0, None, 0, True
    if at and ((reset and now < reset) or (not reset and now - at < cadence)):
        return frac   # a provider reset time means no polling until it passes
    if not forced and not _run.routing.due(name or "", _run.ROOT, R, now, held=paused.get(gw, 0) > now, reset=reset or None)[0]:
        if frac is not None: return frac
        try: return _run.routing.lane_quota(R, name or "", _run.ROOT, now).get("meter_used")
        except Exception: return None
    if now - METER_TRIED.get(gw, 0) < _run.METER_RETRY_S: return None
    METER_TRIED[gw] = now
    try:
        meter_key = _run.api_key(os.path.expanduser(L["key"])) if L.get("key") else _run.pool_key(L)   # the meter is upstream, not the local gateway
        req = urllib.request.Request(L["meter_url"], headers={"Authorization": "Bearer " + meter_key, "User-Agent": "swarm-meter"})
        body = json.load(urllib.request.urlopen(req, timeout=30))
        used = vercel_used(gw, body, L) if "token_pass" in body else None
        if used is None:
            ws = {k: w for k, w in (body.get("windows") or body.get("usage", body)).items() if isinstance(w, dict)}
            used = {k: w["usedFraction"] if "usedFraction" in w else w["percent"] / 100 for k, w in ws.items()}
        frac = max(used.values()) if used else None
        if frac is None:
            METER.pop(gw, None); METER_RESET.pop(gw, None); at, frac = 0, None
            return None
        METER[gw] = (now, frac); METER_TRIED.pop(gw, None)
        body_reset = _body_reset(body, now)
        fallback = now + cadence   # a far weekly or monthly reset never freezes a reading past the lane's cadence
        METER_RESET[gw] = min(x for x in (body_reset, fallback) if x) if (body_reset or fallback) else 0
        with open(_run.ROOT / "POOL_USAGE.tsv", "a") as fh:   # read back by _run.routing.quota_readings; plan share used against jobs started: what a plan's capacity really is
            fh.write(f"{int(now)}\t{gw}\t{starts.get(gw, [0, 0])[1]:g}\t" + " ".join(f"{k}={v:.4f}" for k, v in used.items()) + (f" balance={BAL[gw]:.2f}" if gw in BAL else "") + "\n")
    except Exception:
        if at and now - at > cadence: return None   # stale reading never blocks
    return frac

def _price_mult(L):
    """The current quota window's price multiplier for starts/capacity accounting."""
    return _run.routing.window_of(L, time.time())["price_mult"]


def starts_used(lane):
    """This reset window's starts / budget_jobs, weighted by the current window's price_mult."""
    L = R["lanes"][lane]
    st = starts.get(L["gateway"], [0, 0]); cur = _run.routing.reset_window(L.get("reset", "daily"), time.time())[0]
    return (st[1] if st[0] == cur else 0) / max(1, L.get("budget_jobs", 1)) * _price_mult(L)

def window_used(lane):
    """Used share of the lane's budget this reset window: the meter when set (weighted by price_mult), else starts_used."""
    L = R["lanes"][lane]
    frac = meter_frac(L, lane) if L.get("meter_url") else None
    return starts_used(lane) if frac is None else frac * _price_mult(L)

def pool_count(lane):
    L = R["lanes"].get(lane, {})
    if "pool" in L:
        cur = _run.routing.reset_window(L.get("reset", "daily"), time.time())[0]; st = starts.get(L["gateway"], [0, 0])
        starts[L["gateway"]] = [cur, (st[1] if st[0] == cur else 0) + _price_mult(L)]
        save_pauses()

def eff_cap(lane, now=None):
    return _eff_cap(lane, now)

def _eff_cap(lane, now=None):
    """A pool lane's cap now: routing cap x the current window's cap_mult, or a boost's cap; never above the bounds' upper end or the provider's concurrent-request limit. A held peer does not raise it: that undid the tuner's cuts."""
    L = R["lanes"].get(lane, {}); base = cap.get(lane, 0)
    if "pool" not in L:
        lim = provider_limit(lane)
        return min(base, lim) if lim is not None else base
    now = time.time() if now is None else now
    hi = R.get("bounds", {}).get(lane, [base, base])[1]
    lim = provider_limit(lane)
    if lim is not None: hi = min(hi, lim)
    e = max(1, round(base * _run.routing.window_of(L, now)["cap_mult"])) if base else 0
    if base and (b := boost_of(L, now)) and b.get("cap"): e = max(e, b["cap"])
    return min(e, hi)

def wants_slot(lane, now):
    return _wants_slot(lane, now)

def _wants_slot(lane, now):
    """True while this lane may start work: not held, stopped or halted, and it has not just looked and found nothing it may run.
    A lane whose provider is paused, whose quota is spent or that a host-load hold (or a full host, or a restart drain) stops from
    starting host work wants no slot either: its spare share stays lent while it cannot start, and goes back the moment it can."""
    L = R["lanes"].get(lane) or {}; tool = tools.of(L)
    host_stopped = bool(L.get("boxes_only")) or (tool.checkout and (_run.host_hold(lane) or _run.host_full() or _run.draining() == "restart")) or (tool.plan_stop and not _run.devin_ok(lane))
    return (now >= gated.get(lane, ("", 0))[1] and now >= look_after.get(lane, 0) and now >= lane_stops.get(lane, 0) and not hold_active(lane, now)
            and not paid_halted(lane) and not used_up(L, lane) and not host_stopped)

def slot_cap(lane, now=None):
    now = time.time() if now is None else now
    return _slot_cap(lane, now)

def _slot_cap(lane, now=None):
    """The lane's own share now, plus slots other lanes leave idle, up to the lane's top bound. The total stays fixed and every lane
    that can work keeps its share, so lent slots go back as soon as their owner finds a brief. A lane at 0, a pay-per-use lane, a lane
    still climbing back after a cut and a lane whose provider pushed back since its last success borrow nothing."""
    now = time.time() if now is None else now
    own = eff_cap(lane) if _run.pooled(lane) else cap[lane]
    hi = R.get("bounds", {}).get(lane, [0, 0])[1]
    if (hard := provider_limit(lane)) is not None: own, hi = min(own, hard), min(hi, hard)
    if not own or active[lane] < own or own >= hi or cap[lane] < LANES[lane][3] or R["lanes"].get(lane, {}).get("billing") == "payg": return own
    L = R["lanes"][lane]
    if L.get("boxes_only") and not (_run.routing.is_free_lane(L, lane) and _run.box_guards(lane)): return own
    if {lane, LANES[lane][1], LANES[lane][1] + "-outage"} & backoff.keys(): return own
    kept = sum(max(0, (eff_cap(k) if _run.pooled(k) else cap[k]) - active[k]) for k in LANES if k != lane and wants_slot(k, now))
    return min(hi, active[lane] + max(0, _run.TOTAL - sum(active.values()) - kept))

def paid_halted(lane):
    day = time.strftime("%Y-%m-%d", time.gmtime())
    L = R.get("lanes", {}).get(lane) or {}
    tick = R.get("tick", {})
    ck = (L.get("billing"), L.get("paid"), L.get("floor_usd"), L.get("daily_usd"),
          tick.get("promo_usd"), tick.get("daily_usd"))
    return _memo(("paid", lane, _paid_stamp(), day, ck), _paid_halted, lane)

def _paid_halted(lane):
    """ops_loop's paid_guard wrote PAID_STOP.json for today (UTC) listing this lane: its own day spend passed lane.daily_usd (or tick.daily_usd), its balance hit floor_usd, or its promo lane total passed tick.promo_usd. Plan and free lanes are never halted, even if an old file lists them. A file whose ceiling or floor no longer matches the config, or whose stored spend is at or under that ceiling, is stale and blocks nobody."""
    try: d = json.loads((_run.ROOT / "PAID_STOP.json").read_text())
    except (OSError, ValueError): return False
    if lane not in d.get("lanes", []): return False
    if d.get("day") != time.strftime("%Y-%m-%d", time.gmtime()) and lane not in (d.get("floor") or {}): return False   # an empty balance outlives midnight; a day limit does not
    tick = R.get("tick", {})
    L = R.get("lanes", {}).get(lane)
    billing = L.get("billing") if L is not None else None
    if lane in d.get("promo_lanes", []):
        if billing is not None and str(billing).lower() != "promo": return False
        limit, total = d.get("promo_limit"), d.get("promo_total")
        now_limit = tick.get("promo_usd")
        if limit is None or total is None or now_limit is None: return False
        if float(limit) != float(now_limit): return False
        return float(total) > float(now_limit)
    if L is not None:
        if billing is not None:
            if str(billing).lower() != "payg": return False
        elif "paid" in L and L.get("paid") is not True: return False
    L = L or {}
    floor = d.get("floor")
    stored_floor = floor.get(lane) if isinstance(floor, dict) else None
    if stored_floor is not None:
        if L.get("floor_usd") is None or float(L["floor_usd"]) != float(stored_floor): return False
        return True
    now_limit = daily_limit(L)
    lim = d.get("limit")
    stored_limit = lim.get(lane) if isinstance(lim, dict) else lim
    spend = d.get("spend")
    lane_spend = spend.get(lane) if isinstance(spend, dict) else None
    if stored_limit is not None:
        if float(stored_limit) != now_limit: return False
        if lane_spend is not None and float(lane_spend) <= float(stored_limit): return False
    if lane_spend is not None:
        if float(lane_spend) <= now_limit: return False
    elif "total" in d and float(d.get("total") or 0) <= now_limit: return False
    return True

def daily_limit(L):
    """Dollars this lane may spend in a day: its own daily_usd, else tick.daily_usd."""
    return float(L["daily_usd"] if L.get("daily_usd") is not None else settings.get("tick.daily_usd", R))

def job_cost_cap(lane):
    """The lane's job_usd: dollars after which a running job is stopped; None without one."""
    return float(settings.lane(R["lanes"].get(lane, {}), "job_usd")) or None

def parse_cost(text):
    if not text:
        return None
    matches = re.findall(r'"cost"\s*:\s*(' + _NUM + r')', text)
    if not matches:
        matches = re.findall(r'(?im)^\s*(?:total\s+)?cost(?:\s+usd)?\s*[:=]\s*\$?\s*(' + _NUM + r')\s*$', text)
    if not matches:
        return None
    total = sum(map(float, matches))
    return total if math.isfinite(total) else None

def job_over_cap(lane, log):
    """(spent, cap) when a job's running cost in its log passes its lane's job_usd, else None."""
    cap = job_cost_cap(lane)
    if cap is None: return None
    try: spent = parse_cost(log.read_text(errors="replace")) or 0.0
    except Exception: return None
    return (spent, cap) if spent > cap else None

def used_up(L, name=None):
    """_used_up(), kept _run.USED_TTL s per lane."""
    lane = name or _run._lane_name_of(L)
    at, v = _used.get((_run.ROOT, lane), (0, None))
    if time.time() - at >= _run.USED_TTL:
        v = (plan_used(lane) or 0) >= 0.98; _used[(_run.ROOT, lane)] = (time.time(), v)
    return v

def pool_members(pool):
    """Lanes of a pool: the free pool is derived from the free test, every other pool from the lanes' own `pool` setting."""
    if pool == "free":
        return [k for k, M in R["lanes"].items() if k in LANES and _run.routing.is_free_lane(M, k)]
    return [k for k, M in R["lanes"].items() if k in LANES and M.get("pool") == pool]

def _pool_open(k, M, now):
    """A pool lane that may take work now: cap above zero, under cap, unheld, not spent or paid-halted."""
    cap_k = eff_cap(k)
    return cap_k > 0 and active.get(k, 0) < cap_k and not hold_active(k, now) and not used_up(M, k) and not paid_halted(k)


def pool_fair(lane, now=None):
    """(ready {lane: cap}, 24h counts, fair shares, starved lanes) for the lane's pool: healthy, unheld, under-cap, non-fallback lanes."""
    now = time.time() if now is None else now
    pool = R["lanes"].get(lane, {}).get("pool")
    if not pool: return {}, {}, {}, set()
    ready = {}
    for k, M in R["lanes"].items():
        if k not in LANES or M.get("fallback") or M.get("pool") != pool: continue
        if not _pool_open(k, M, now): continue
        ready[k] = eff_cap(k)
    counts = _run.feed.lane_counts(_run.ROOT, now)
    seven = _run.feed.lane_counts(_run.ROOT, now, 7 * 24)
    fair = _run.feed.fair_shares(ready, counts, seven)
    return ready, counts, fair, _run.feed.starved(ready, counts, fair)

def pool_peers(lane, now=None):
    """Unheld, under-cap, non-fallback pool siblings (free kinds excluded) that could take work beside this lane."""
    L = R["lanes"].get(lane, {})
    if "pool" not in L: return []
    now = time.time() if now is None else now
    return [k for k, M in R["lanes"].items() if k != lane and M.get("pool") == L["pool"] and not M.get("fallback")
            and _run.routing.lane_kind(M, k) != "free" and _pool_open(k, M, now)]

def plan_usd(lane):
    try: return float((R["lanes"].get(lane) or {}).get("plan_usd") or 0)
    except (TypeError, ValueError): return 0.0

def over_go(lane, tid, want, *brief):
    """A plan lane in OpenCode Go's pool runs at most twice Go's jobs while Go could start this brief itself.
    Never leaves a brief waiting: a pinned one, one 30 min old, or one Go refuses (full, held, spent, tried) goes to any lane."""
    L = R["lanes"].get(lane) or {}
    go = next((k for k in LANES if go_plan_lane(k) and plan_usd(k) and R["lanes"][k].get("pool") == L.get("pool")), None)
    if not go or go == lane or want == lane or not plan_usd(lane) or brief[-1] > 1800: return False
    return active.get(lane, 0) >= max(1, 2 * active.get(go, 0)) and not _run.lane_refuses_brief(go, tid, want, *brief)

def _lane_unavailable(lane, L, now, slots=False):
    """This lane cannot start now: held, at its effective (or borrowed-slot) cap, or spent."""
    cap_now = slot_cap(lane) if slots else eff_cap(lane)
    return hold_active(lane, now) or active.get(lane, 0) >= cap_now or used_up(L, lane)


def pool_yield_targets(lane, now=None):
    n = time.time() if now is None else now
    return set(_pool_yield_targets(lane, n))

def _pool_yield_targets(lane, now=None):
    """Lanes this lane should leave the next brief to (same preference order as pool_yield); empty when it should take it."""
    L = R["lanes"].get(lane, {})
    lk = _run.routing.lane_kind(L, lane)
    billing_payg = str(L.get("billing", "")).lower() == "payg"
    if "pool" not in L and not billing_payg and lk != "free": return set()
    now = time.time() if now is None else now
    if _lane_unavailable(lane, L, now): return set()
    if lk == "free":   # free lanes balance by running/cap share: a busier free lane leaves the brief to a less busy open one
        mine = active.get(lane, 0) / max(1, eff_cap(lane))
        return {k for k in pool_members("free")
                if k != lane and _pool_open(k, R["lanes"][k], now)
                and active.get(k, 0) / max(1, eff_cap(k)) < mine - 1e-9}
    if billing_payg:
        return {k for k, M in R["lanes"].items() if k != lane and k in LANES
                and (str(M.get("billing", "")).lower() in ("plan", "promo")
                     or (not M.get("billing") and _run.routing.lane_kind(M, k) == "flat"))}
    peers = set(pool_peers(lane, now))
    if L.get("fallback") or lk == "payg":   # pay-as-you-go: plan lanes with room get first look
        return peers
    ready, counts, fair, starving = pool_fair(lane, now)
    starving = {k for k in starving if not over_quota_target(k, now)}   # never feed a lane already over its quota target, even below job-fair
    flat_targets = mine = None
    # flat plans converge: prefer the lane with the lowest used_pct/target, ties by free slots
    if lk == "flat":
        flat_peers = [k for k in peers if _run.routing.is_flat_plan(R["lanes"][k], k)]
        if flat_peers:
            mine, free_mine = quota_ratio(lane, now), eff_cap(lane) - active.get(lane, 0)
            flat_targets = set()
            for k in flat_peers:
                rk, free_k = quota_ratio(k, now), eff_cap(k) - active.get(k, 0)
                if rk < mine - 1e-9 or (abs(rk - mine) <= 1e-9 and free_k > free_mine): flat_targets.add(k)
            if not flat_targets and mine <= 0 and (cheaper := {k for k in flat_peers if 0 < plan_usd(k) < plan_usd(lane) and quota_ratio(k, now) <= mine + 1e-9}):
                return cheaper   # no reading to pace by: finish the smallest plans first among peers not ahead
            if mine > 1.0 + 1e-9 and flat_targets and over_quota_target(lane, now):   # over its quota target: yield to an able lower-share sibling even below job-fair
                return flat_targets
    if lane in ready and counts.get(lane, 0) < fair.get(lane, 0): return set()   # starvation guard: below fair share, never yield to a lane ahead
    if starving - {lane}: return starving - {lane}   # a starved sibling gets the next eligible brief first
    if flat_targets is not None: return flat_targets
    mine = window_used(lane) if mine is None else mine
    return {k for k in peers if window_used(k) < mine}

def pool_yield(lane):
    return _pool_yield(lane)

def _pool_yield(lane):
    """True: take nothing (this lane is held or at its effective cap). "share": a plan lane or pool sibling should get the next brief. Else False."""
    L = R["lanes"].get(lane, {})
    lk = _run.routing.lane_kind(L, lane)
    if "pool" not in L and str(L.get("billing", "")).lower() != "payg" and lk != "free": return False
    now = time.time()
    if _lane_unavailable(lane, L, now, slots=True): return True
    return "share" if pool_yield_targets(lane, now) else False

def _pool_member_can_start(k, tid, want, cwd, body, opts, rv, tier, age, now):
    """Cheap checks first, then the lane's own refusal: whether pool member k can really start this brief now."""
    M = R["lanes"].get(k, {})
    if not _pool_open(k, M, now): return False
    if want == "any" and not settings.lane(M, "any"): return False
    if M.get("boxes_only"):
        if (not _run.box_available() or not _run.box_slot_free(k) or _run.box_block_reason(k)
                or _run.host_only(tid, opts, cwd, body, k)): return False
    return not _run.lane_refuses_brief(k, tid, want, cwd, body, opts, rv, tier, age, as_pool_member=True)

def pool_can_take(pool, tid, want, cwd, body, opts, rv, tier, age):
    """True when a member of this pool can really start this brief now."""
    now = time.time()
    return any(_pool_member_can_start(k, tid, want, cwd, body, opts, rv, tier, age, now) for k in pool_members(pool))

def go_plan_lane(lane):
    """True when this lane's gateway draws on a flat Go-style plan (its meter and hold are the Go one)."""
    provider = (LANES.get(lane) or (None, None))[1]
    return provider in settings.get("quota.go_plan_gateways", R)

def long_hold_backed(lane, hold, now=None):
    """A hold past the normal 2 h backoff needs the gateway meter to back it: on the Go plan, a rolling/weekly/monthly
    window at go_stop_percent. A missing or stale meter never idles Go for a day on one quota line."""
    now = time.time() if now is None else now
    if hold - now <= 7200 or not go_plan_lane(lane): return True
    m = _run.routing.go_meter(_run.ROOT / "METERS.md", now=now)
    if not m or m.get("stale"): return False
    stops = _run.GO_STOP if isinstance(_run.GO_STOP, dict) else {k: _run.GO_STOP for k in _GO_WINS}
    used = m.get("used") or {}
    return any(k in used and used[k] >= min(float(v), 100) for k, v in stops.items())

def go_ok():
    """Read the Go usage meter at most every 5 minutes. A failed read keeps the last answer only while it is fresh; a window reset or a stale reading never blocks."""
    with lock:
        now = time.time()
        if now - meter[0] < 300:
            return meter[1]
        if meter[1] is False and meter[3] and now >= meter[3]:   # the window reset: clear the block
            meter[1] = True
        if meter[1] is False and meter[3] and now < meter[3]: return False   # held until a known reset: no read until it passes
        meter[0] = now
        try:
            req = urllib.request.Request("https://opencode.ai/inference/go/v1/usage",
                                         headers={"Authorization": "Bearer " + _run.api_key(), "User-Agent": "swarm-meter"})
            with urllib.request.urlopen(req, timeout=30) as fh:
                body = json.load(fh)
            usage = body.get("usage", body)
            used = {k: usage[k]["percent"] for k in _run.GO_STOP}
            resets = {k: usage[k].get("resetsAt") for k in _GO_WINS if isinstance(usage.get(k), dict) and usage[k].get("resetsAt")}
            ok = all(used[k] < min(_run.GO_STOP[k], 100) for k in _run.GO_STOP)
            epochs = [e for e in (_run.routing._ts(v, now, True) for v in resets.values()) if e]
            meter[2], meter[3] = now, min(epochs) if epochs else 0
            try:   # METERS.md go line follows the live endpoint (devin lines are hand-written, now dated)
                mp = _run.ROOT / "METERS.md"
                keep = [l for l in mp.read_text().splitlines() if not l.startswith("go ")]
                parts = [f"{k}={used[k]}" for k in used] + [f"reset_{k}={resets[k]}" for k in _GO_WINS if k in resets]
                keep.append("go " + " ".join(parts) + time.strftime(" at=%Y-%m-%d %H:%MZ", time.gmtime(now)) + ("" if ok else " (held)"))
                mp.write_text("\n".join(keep) + "\n")
            except OSError: pass
            if ok != meter[1]:
                _run.note("go", "-", "open" if ok else "held", used)
            meter[1] = ok
        except Exception as e:
            _run.note("go", "-", f"meter read failed {type(e).__name__}")
            if getattr(e, "code", 0) >= 500:   # a 503 from the usage endpoint is a provider outage: hold Go starts, the 5-minute re-read is the probe
                if meter[1]:
                    _run.note("go", "-", "outage: held until the usage endpoint answers 200", e.code)
                    meter[1] = False; meter[3] = 0
            if meter[2] and now - meter[2] > _run.GO_MAX_AGE_S:   # a stale reading never blocks
                if not meter[1]: _run.note("go", "-", "meter stale, hold lifted (last good read over 5 h old)")
                meter[1] = True
        return meter[1]

