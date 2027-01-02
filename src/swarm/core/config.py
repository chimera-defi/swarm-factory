"""Read, validate and atomically save the one routing config file, plus its hold, cache and brief helpers.
The config is plain JSON data. Validation returns human-readable error strings instead of raising; callers decide whether to stop."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from contextlib import contextmanager
from contextvars import ContextVar

from . import tools

ROUTING_NAME = "routing.json"   # filename only, for callers that recognise a swarm dir

def _env_path():
    """SWARM_ROUTING, else ~/.config/swarm/routing.json; an installation that only has the older folder keeps using it."""
    if named := os.environ.get("SWARM_ROUTING"): return pathlib.Path(named)
    if home := os.environ.get("CRSS_HOME"): return pathlib.Path(home).expanduser() / ROUTING_NAME
    old = pathlib.Path("~/.config/crss").expanduser() / ROUTING_NAME
    new = pathlib.Path("~/.config/swarm").expanduser() / ROUTING_NAME
    return old if old.exists() and not new.exists() else new

PATH = _INIT_PATH = _env_path()
LANE_KEYS = {"tool", "model", "gateway", "privacy", "cap", "time_limit_s", "cost"}
# Brief header keys: one list. The swarm CLI (KEYS/OPTIONAL), the runner (OPT_LINE/HEADER_KEYS) and core.history (OPTION_RE) build theirs from it.
HEADER_KEYS = frozenset("cwd lane where host_why by notify run collect paths model tier priority pri session keep variant speed parallel frame consumes scratch check output review worktree branch campaign campaign_from timeout after repo commit privacy media cache preflight".split())
OPTIONAL_KEYS = HEADER_KEYS - {"cwd", "lane"}   # header lines that may follow the cwd:/lane: pair
# Scheduler/tool tuning knobs live in routing.json "tuning" (or the matching schedule/limits/tick key); these are only fallbacks for older configs.
TUNING_DEFAULTS = {
    "skip_superseded_reviews": True, "job_token_cap": 0,
    "max_attempts": 4, "rate_attempts": 4, "go_max_age_s": 5 * 3600, "meter_retry_s": 300,
    "mem_reserve_kb": 1_000_000, "heavy_bytes": 10_000_000, "hamster_max": 26000,
    "default_priority": 5, "provider_retry_s": 60, "after_grace_s": 120, "stream_quiet_s": 20,
    "stall_work_s": 300, "stall_review_s": 900,
}

GIT_CACHE = {}   # (tag, repo, args) -> (ts, (rc, value)): read-only git repeats within one process, cleared before any mutating call
_FILE_CACHE = {}   # (path, mtime_ns, size) -> text: a file's bytes are cached while its stat is unchanged
_GIT_WRITE_CMDS = frozenset("checkout switch merge rebase cherry-pick cherry commit push fetch pull update-ref tag stash clean restore apply am gc prune worktree symbolic-ref mv rm reset revert replace notes filter-branch bisect bundle".split())

NOOP_RETRY_LINE = ("A previous attempt on {lane} made no changes; if you still find nothing to change, "
                   "say exactly why with file:line evidence.")
GENERATED_NOOP_IDS = ("rv", "res-", "resb-", "rb-", "rbb-", "split-", "surge-", "supply-", "landprep-", "landhost-")   # ids the swarm gives jobs that may end without a change
REPORT_ONLY_TEXT = re.compile(r"(?im)(?:^[ \t]*(?:(?:report|read)[-_ ]?only|readonly)[ \t]*:|^[ \t]*(?:mode|type|task)[ \t]*[:=][ \t]*(?:report|read)[-_ ]?only\b|\bthis (?:is|brief is) (?:a )?(?:report|read)[-_ ]?only\b|\b(?:report|read)[-_ ]?only (?:task|scan|audit|analysis|brief|report|sweep|reconciliation)\b|\bwrite (?:the |a |an )?(?:tsv|report|verdict|backlog|reconciliation)\b[^\n]{0,80}\.(?:tsv|csv|md)\b|\bdo not\s+(?:delete\s+or\s+move|delete|move|change|modify|touch)\s+any\s+(?:ref|refs|branch|branches)\b|\breport only\b[^\n]{0,40}\bno (?:code|files?|repo) (?:change|edit)|\bno code change\b|\bno (?:files?|repo) changes?\b(?! (?:outside|other than|except|beyond|besides|to|in)\b)|\bchange no (?:code|files?)\b|\bcommit nothing\b|\bwrite nothing\b(?! (?:outside|other than|else|except|beyond|besides|but)\b)|\ba check only(?=[ \t]*(?:[.;,)]|$))|\bcheck[- ]only (?:job|task|brief)\b|\bno files? (?:written|changed)\b|\bread[- ]only\b[^\n]{0,30}\b(?:task|scan|audit|analysis|review|triage|report|sweep|reconciliation|brief)\b|\b(?:task|scan|audit)\s*[:(-]\s*read[- ]only\b|\b(?:analysis|review|triage|brief)\b[^\n]{0,10}\bread[- ]only\b|\bread only\b[,;:]?[^\n]{0,20}\b(?:one )?report\b|\bif (?:the )?(?:finding|point|problem|issue|gain)\b[^\n]{0,60}\b(?:does not reproduce|not reproduce|negligible)\b)")
# the brief itself is said to write nothing, as its own statement; "no code change" or "write nothing in src/" is what a docs build says
WRITES_NOTHING = re.compile(r"(?im)(?:^[ \t]*(?:(?:report|read)[-_ ]?only|readonly)[ \t]*:|^[ \t]*(?:mode|type|task)[ \t]*[:=][ \t]*(?:report|read)[-_ ]?only\b|(?:^|[.;:][ \t]+)[ \t]*(?:this is )?(?:an? |one )?(?:report|read)[-_ ]?only (?:task|scan|audit|analysis|brief|report|sweep|reconciliation|review|triage)\b|\b(?:commit|write) nothing(?=[ \t]*(?:[.;,)]|$))|\ba check only(?=[ \t]*(?:[.;,)]|$))|\bcheck[- ]only (?:job|task|brief)(?=[ \t]*(?:[.;,)]|$)))")
CONFLICT_OR_REBASE = re.compile(r"(?i)\b(?:resolve (?:the )?conflicts?|rebase\b[^\n]*\bonto (?:the )?(?:current )?main)\b")
_REQUIRED_HOLD_KEYS = ("repo", "owner", "until", "why")

# Everything about one installation (session names, the bus, its own paths) is the routing file's "site" block; these are the neutral values.
SITE_NEUTRAL = {
    "audit": "audit",
    "launcher": "launcher", "coordinator": "coordinator", "status": "swarm-status", "fallback": "swarm-status",
    "org": "", "bus": "",   # path of the message-bus CLI; empty posts nothing
    "owners": {}, "desks": {}, "base_owners": [],
    "priv_reports": "~/.swarm/priv_reports", "rulings": "~/.swarm/rulings", "workspace_roots": [],
    "opencode_key": "~/.config/swarm/secrets/opencode.key", "token_usage": "", "private_paths": [], "routing_docs": [],
    "mergiraf_bin": "~/.local/bin/mergiraf", "mailbox_usage": "",
    "opencode_db": "~/.local/share/opencode/opencode.db",
    "agent37_key": "~/.config/swarm/secrets/agent37.key", "hamster_secrets": "~/.config/swarm/secrets/hamster",
    "doctor_cache": "~/.cache/swarm-doctor", "mailbox_registry": "",
    "meters_file": "~/.config/swarm/meters.json", "sysstat_dir": "/var/log/sysstat",
    "local_state": "~/.local/state", "ledger": "", "drafts": "",
    "hamster_instance": "", "hamster_org": "",
    "retired": {},   # seat that is gone -> the successor that reads its mail
    "own_sessions": [],   # name prefixes of the sessions restarted last
    "repeats": "", "dup_lint": "", "weekly_limit": "",   # paths; empty skips the reader
    "supply_only": {},   # repo name -> regex of the only paths supply passes may read
    "supply_words": [],   # path regexes supply passes skip, on top of the generic ones
    "first_repos": [], "first_jobs": [],   # tier 0: words on a brief's first line, job id prefixes
    "usual_places": [], "project_prefixes": [],
    "box_host": "", "box_key": "",   # ssh target and key of the CPU box the load alarm reads; empty host skips it
    "regress_to": "",   # session the regression alarms message; empty prints only
    "quota_session": "",   # session that reads signed-in browser pages for quota; empty sends nothing
}


def role(key):
    """Configured session name for a swarm role (launcher, coordinator, swarm desk = site.desks.swarm else fallback) or site key (org); empty when unset: whoever asks skips that step. Retired seats map to their successor."""
    desks = site("desks") or {} if key == "swarm" else {}
    value, label = (desks.get("swarm") or site("fallback"), "desks.swarm" if desks.get("swarm") else "fallback") if key == "swarm" else (site(key), key)
    value = str(value or "").strip()
    return "" if value == SITE_NEUTRAL.get(label) else successor(value)


_CFG_CACHE = {}   # (path, mtime_ns, size) -> parsed config: site() is read for every queued brief on every tick

def _parsed(p):
    """The config file parsed once per stat: an unchanged file is not re-parsed, an edited one (new mtime or size) is."""
    try: st = os.stat(p)
    except OSError: return {}
    key = (str(p), st.st_mtime_ns, st.st_size)
    if (hit := _CFG_CACHE.get(key)) is not None: return hit
    try: cfg = json.loads(pathlib.Path(p).read_text(errors="replace"))
    except (OSError, ValueError): cfg = {}
    if len(_CFG_CACHE) > 8: _CFG_CACHE.clear()
    _CFG_CACHE[key] = cfg
    return cfg

def _block(name):
    """One top-level object of the config file; {} when it is missing or unreadable."""
    cfg = _parsed(_env_path() if PATH == _INIT_PATH else PATH)
    block = cfg.get(name) if isinstance(cfg, dict) else None
    return block if isinstance(block, dict) else {}


def burn(key, default):
    """A number of the burn tier in force: an optional file burn-tier beside the config, {"numbers": {...}, "until": epoch}; default when there is none or it has ended."""
    try:
        rec = json.loads(_env_path().with_name("burn-tier").read_text())
        ended = rec.get("until") is not None and time.time() >= rec["until"]
        value = None if ended else rec["numbers"].get(key)
    except (OSError, ValueError, TypeError, AttributeError, KeyError): return default   # a broken file is no tier
    return value if _is_number(value) and abs(value) < float("inf") else default   # nan and inf are not numbers of a tier


def site(key):
    """One installation setting: the config's site block, else neutral."""
    return _block("site").get(key, SITE_NEUTRAL[key])


def successor(name):
    """A seat with a retired seat mapped to the successor that reads its mail."""
    value = str(name or "").strip()
    return (site("retired") or {}).get(value, value) if value else name


def status_recipient():
    """The status seat with a retired seat mapped to its successor."""
    return successor(site("status"))


def review_rule():
    """(two reviews, another model reviews): the `review` block, off by default. Both must say land, and after a change both must approve the current content."""
    r = _block("review")
    return r.get("count", 1) == 2, r.get("other_model", False) is True


def has_checkout(lane_conf):   # can it open the repo and run tests? a one-prompt API tool cannot
    return lane_conf.get("checkout", tools.of(lane_conf).checkout)


def review_shrink():
    """True when low-risk docs-only diffs skip their review and tiny code reviews are shortened: review.shrink_low_risk."""
    return _block("review").get("shrink_low_risk", False) is True


def site_path(key):
    """A site setting that is a path, ~ expanded; None when unset."""
    value = site(key)
    return pathlib.Path(os.path.expanduser(value)) if value else None


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _bad_types(value):
    """True unless value is a list of job types from build|review|scan|plan (absent = all types)."""
    return not isinstance(value, list) or not all(t in ("build", "review", "scan", "plan") for t in value)


def _valid_key_ref(value):
    if not isinstance(value, str):
        return False
    kind, sep, name = value.partition(":")
    return bool(sep and kind in ("env", "file") and name.strip())


def _str_list(value):
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _walk_key_refs(node, path, errors):
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            if key not in ("key_ref", "key_refs"):
                _walk_key_refs(value, child, errors); continue
            if key == "key_ref" or not isinstance(value, (dict, list)):
                pairs = [(child, value)]
            elif isinstance(value, dict):
                pairs = [(f"{child}.{k}", v) for k, v in value.items()]
            else:
                pairs = [(f"{child}[{i}]", v) for i, v in enumerate(value)]
            errors.extend(f"{where}: key_ref must start with env: or file: (got {ref!r})" for where, ref in pairs if not _valid_key_ref(ref))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _walk_key_refs(item, f"{path}[{i}]" if path else f"[{i}]", errors)


def _validate_holds(holds, label, errors):
    if holds is None:
        return
    if isinstance(holds, dict):
        items = [("", holds)] if any(k in holds for k in _REQUIRED_HOLD_KEYS) else list(holds.items())
    elif isinstance(holds, list):
        items = list(enumerate(holds))
    else:
        errors.append(f"{label}: must be a list or object of holds")
        return
    for name, hold in items:
        where = f"{label}[{name}]" if name != "" else label
        if not isinstance(hold, dict):
            errors.append(f"{where}: hold must be an object with repo, owner, until, why (got {type(hold).__name__})")
            continue
        errors.extend(f"{where}: hold is missing {key!r}" for key in _REQUIRED_HOLD_KEYS if key not in hold)
        errors.extend(f"{where}.{key}: hold field must not be empty" for key in _REQUIRED_HOLD_KEYS
                      if key in hold and (hold[key] is None or str(hold[key]).strip() == ""))
        if "branch" in hold and (not isinstance(hold["branch"], str) or not hold["branch"].strip()):
            errors.append(f"{where}.branch: hold branch must be a non-empty branch name")


def _number_problem(value, label, lo, hi, required=False):
    if value is None: return f"{label}: required" if required else None
    if not _is_number(value): return f"{label}: must be a number (got {value!r})"
    if hi is not None and value > hi: return f"{label} must be <= {hi} (got {value})"
    if lo is not None and value < lo: return f"{label} must be >= {lo} (got {value})"
    return None


def _local_url(value):
    if not isinstance(value, str):
        return True   # the string rule already names this problem
    try:
        u = urlsplit(value); host, port = u.hostname, u.port
    except ValueError:
        u, host, port = None, None, None
    return bool(u and u.scheme in ("http", "https") and host in ("127.0.0.1", "localhost")
                and "\\" not in u.netloc and (port is None or 0 < port < 65536))


_TYPE_RULES = {
    "number": _is_number,
    "number?": lambda v: v is None or _is_number(v),
    "strlist": _str_list,
    "local-url": _local_url,
    "model-map": lambda v: not isinstance(v, dict) or all(isinstance(k, str) and _str_list(x) for k, x in v.items()),
}


def _type_ok(value, kind):
    if kind is int: return isinstance(value, int) and not isinstance(value, bool)
    return _TYPE_RULES[kind](value) if isinstance(kind, str) else isinstance(value, kind)


# Validation data: (key, type, extra rule, error). A rule runs only after the type matches.
SECTION_RULES = {
    "fill": (
        ("skip", "strlist", None, "fill.skip must be a list of kind names"),
        ("surge", "strlist", None, "fill.surge must be a list of kind names"),
        ("surge_max", int, lambda v: v >= 0, "fill.surge_max must be a non-negative integer"),
    ),
    "frames": (
        ("enabled", bool, None, "frames.enabled must be true or false"),
        ("ab", "number?", lambda v: v is None or 0 <= v <= 1, "frames.ab must be a number 0..1"),
        ("eval_gate", bool, None, "frames.eval_gate must be true or false"),
        ("off_lanes", list, None, "frames.off_lanes must be a list of lanes"),
        ("build_good", bool, None, "frames.build_good must be true or false"),
    ),
    "privacy": (
        ("redact", "strlist", None, "privacy.redact must be a list of marker names"),
    ),
    "gateway": (
        ("url", str, None, "gateway.url must be a URL"),
        ("url", "local-url", None, "gateway.url must be local (127.0.0.1 or localhost only)"),
        ("key_file", str, None, "gateway.key_file"),
    ),
}


def _violations(bag, rules):
    return [message for key, kind, rule, message in rules
            if key in bag and not (_type_ok(bag[key], kind) and (rule is None or rule(bag[key])))]


def _validate_sections(cfg, errors):
    for section, rules in SECTION_RULES.items():
        if section in cfg:
            bag = cfg[section]
            if isinstance(bag, dict): errors.extend(_violations(bag, rules))
            else: errors.append(f"{section} must be an object")
    bag = lambda section, key: (cfg.get(section) if isinstance(cfg.get(section), dict) else {}).get(key)
    marks = bag("privacy", "markers")
    for key, patterns in (("privacy.markers", list(marks.values()) if isinstance(marks, dict) else marks), ("review.sensitive", bag("review", "sensitive"))):
        try: [re.compile(p) for p in patterns or []]
        except (re.error, TypeError) as e: errors.append(f"{key}: not a regular expression: {e}")


def _validate_lane(name, l, errors):
    err = errors.append
    if tools.ready() and not tools.of(l).needs_model: l.setdefault("model", None)
    if not LANE_KEYS <= set(l): err(f"lane {name} lacks {sorted(LANE_KEYS - set(l))}")
    if l.get("privacy") not in ("public", "safe", "any"): err(f"lane {name} privacy")
    if "sandbox" in l and not isinstance(l.get("sandbox"), bool): err(f"lane {name} sandbox must be true or false")
    if why := tools.problem(l): err(f"lane {name} {why}")
    if "pool" in l and str(l.get("reset", "")).partition(":")[0] not in ("rolling", "daily", "weekly", "monthly"): err(f"lane {name} pool needs reset")
    if "key" in l and "base_url" not in l: err(f"lane {name} key needs base_url")
    if (max_cap := l.get("max_cap")) is not None:
        if msg := _number_problem(max_cap, f"lanes.{name}.max_cap", 0, None): err(msg)
        cap = l.get("cap")
        if _is_number(max_cap) and _is_number(cap) and cap > max_cap:
            err(f"lanes.{name}.cap must be <= max_cap (got {cap} > {max_cap})")
    gw = l.get("gateway")
    if gw is True:   # route this lane through the local gateway; pause key becomes gw-<lane>
        if all(l.get(k) for k in ("pool", "model", "base_url", "key")): l["via_gateway"], l["gateway"] = True, f"gw-{name}"
        else: err(f"lane {name} gateway: true needs pool, model, base_url and key")
    elif "gateway" in l and not (isinstance(gw, str) and gw): err(f"lane {name} gateway must be a pause key string or true")
    cm = l.get("codemode")
    if cm is not None:
        if not isinstance(cm, dict) or not set(cm) <= {"share", "bin", "types"}: err(f"lane {name} codemode keys")
        else:
            share = cm.get("share")
            if not _is_number(share) or not 0 <= share <= 1: err(f"lane {name} codemode.share must be a number 0..1")
            if "bin" in cm and not (isinstance(cm["bin"], str) and cm["bin"]): err(f"lane {name} codemode.bin must be a path string")
            if _is_number(share) and share > 0 and not (isinstance(cm.get("bin"), str) and cm["bin"]): err(f"lane {name} codemode.bin is required when share > 0")
            if "types" in cm and _bad_types(cm["types"]): err(f"lane {name} codemode.types must list build|review|scan|plan")
    sp = l.get("spotlight")
    if sp is not None:
        if not isinstance(sp, dict) or not set(sp) <= {"share", "repos", "types"}: err(f"lane {name} spotlight keys")
        else:
            share = sp.get("share")
            if not _is_number(share) or not 0 <= share <= 1: err(f"lane {name} spotlight.share must be a number 0..1")
            repos = sp.get("repos")
            if "repos" not in sp or not isinstance(repos, list) or not all(isinstance(r, str) and r for r in repos): err(f"lane {name} spotlight.repos must be name strings")
            if "types" in sp and _bad_types(sp["types"]): err(f"lane {name} spotlight.types must list build|review|scan|plan")


def _validate_routing(cfg):
    errors = []
    errors.extend(f"{k}: required section must be an object" for k in ("lanes", "kinds", "repos", "schedule") if not isinstance(cfg.get(k), dict))
    if isinstance(cfg.get("schedule"), dict) and (msg := _number_problem(cfg["schedule"].get("total"), "schedule.total", 0, None, required=True)):
        errors.append(msg)
    lanes = cfg["lanes"] if isinstance(cfg.get("lanes"), dict) else {}
    for name, l in lanes.items():
        if isinstance(l, dict): _validate_lane(name, l, errors)
        else: errors.append(f"lane {name}: must be an object")
    for kind, order in (cfg.get("kinds") if isinstance(cfg.get("kinds"), dict) else {}).items():
        if not isinstance(order, (list, tuple, set)) or not set(order) <= set(lanes):
            errors.append(f"kind {kind} names an unknown lane")
    repos = cfg.get("repos") if isinstance(cfg.get("repos"), dict) else {}
    errors.extend(f"repos.{k}: required" for k in ("workspace", "public", "safe", "private", "shared_dirs") if k not in repos)
    si = repos.get("shared_inputs")
    if si is not None:
        if not isinstance(si, dict) or not all(isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) and x for x in v) for k, v in si.items()):
            errors.append("repos.shared_inputs must map a project path to a list of input paths")
    if "parallel" in repos and not (isinstance(repos["parallel"], bool) or _str_list(repos["parallel"])):
        errors.append("repos.parallel must be true or a list of repo dirs")
    _validate_sections(cfg, errors)
    frame_keys = {"head", "tail", "name", "version", "measure", "next", "share", "salt", "append", "lanes", "kinds", "ids", "requires"}
    part = lambda bag, key: bag[key] if isinstance(bag.get(key), dict) else {}
    frames = part(cfg, "frames")
    for section, bag in (("frames", {k: v for k, v in frames.items() if k not in ("salts", "templates")}), ("frames.templates", part(frames, "templates")), ("templates", part(cfg, "templates"))):
        for k, v in bag.items():
            if isinstance(v, dict) and not set(v) <= frame_keys: errors.append(f"{section}.{k} keys")
            if isinstance(v, dict) and isinstance(v.get("next"), dict) and not set(v["next"]) <= frame_keys: errors.append(f"{section}.{k}.next keys")
    if "tuning" in cfg:
        t = cfg.get("tuning")
        if not isinstance(t, dict): errors.append("tuning must be an object")
        else: errors.extend(f"tuning.{k} must be a non-negative number or true/false" for k, v in t.items() if not (isinstance(v, bool) or _is_number(v) and v >= 0))
    if "review" in cfg:
        r = cfg["review"] if isinstance(cfg["review"], dict) else {"count": 0}
        if type(r.get("count", 1)) is not int or r.get("count", 1) not in (1, 2) or not isinstance(r.get("other_model", False), bool) or not isinstance(r.get("shrink_low_risk", True), bool): errors.append("review must be {count: 1 or 2, other_model: true or false, shrink_low_risk: true or false}")
    landing = cfg.get("landing")
    _validate_holds(landing.get("hold") if isinstance(landing, dict) else None, "landing.hold", errors)
    _walk_key_refs(cfg, "", errors)
    return errors


def validate(cfg):
    """Return every config problem; an empty list means the config is valid."""
    if not isinstance(cfg, dict):
        return ["config must be a JSON object"]
    return _validate_routing(cfg)


_REQUIRED_SECTIONS = frozenset(("lanes", "kinds", "repos", "schedule"))


def _optional_error_path(msg, cfg):
    """The (path, list key) an error names when it belongs to an optional top-level section, else None."""
    m = re.match(r"([A-Za-z_][\w.-]*)(?:\[([^\]]*)\])?", msg)
    if not m:
        return None
    parts = m.group(1).split(".")
    if parts[0] in _REQUIRED_SECTIONS or parts[0] not in cfg:
        return None
    return parts, m.group(2)


def _drop_key(cfg, parts, key):
    node = cfg
    for p in parts[:-1]:
        if not isinstance(node, dict) or p not in node:
            return False
        node = node[p]
    if not isinstance(node, dict) or parts[-1] not in node:
        return False
    if key is None:
        node.pop(parts[-1]); return True
    holder = node[parts[-1]]
    if isinstance(holder, list) and key.isdigit() and int(key) < len(holder):
        holder.pop(int(key)); return True
    if isinstance(holder, dict) and key in holder:
        holder.pop(key); return True
    return False


def _holder_list(cfg, parts):
    node = cfg
    for p in parts[:-1]:
        if not isinstance(node, dict) or p not in node:
            return None
        node = node[p]
    holder = node.get(parts[-1]) if isinstance(node, dict) else None
    return holder if isinstance(holder, list) else None


def _warn_optional(cfg, errors):
    """Drop bad optional keys with a warning (defaults apply); return the errors that still stop the load."""
    remaining, dropped, list_drops = [], set(), {}
    def warn(msg):
        print(f"routing file warning: ignoring bad optional key: {msg}", file=sys.stderr)
    for msg in errors:
        path = _optional_error_path(msg, cfg)
        ident = (tuple(path[0]), path[1]) if path else None
        if not ident:
            remaining.append(msg); continue
        if ident in dropped:
            dropped.add(ident); warn(msg); continue
        parts, key = path
        holder = _holder_list(cfg, parts) if key is not None and key.isdigit() else None
        if holder is not None and int(key) < len(holder):
            list_drops.setdefault(tuple(parts), []).append((int(key), msg))
            dropped.add(ident); warn(msg); continue
        if _drop_key(cfg, parts, key):
            dropped.add(ident); warn(msg)
        else:
            remaining.append(msg)
    for parts, items in list_drops.items():
        holder = _holder_list(cfg, list(parts))
        by_index = {}
        for i, msg in items:
            by_index.setdefault(i, []).append(msg)
        for i in sorted(by_index, reverse=True):
            if holder is None or i >= len(holder):
                remaining.extend(by_index[i])
            else:
                holder.pop(i)
    return remaining


def _read(path, lenient=False):
    try:
        r = json.loads(pathlib.Path(path).read_text())
    except Exception as e:
        raise SystemExit(f"routing file {path} is bad: {type(e).__name__}: {e}")
    errors = validate(r)
    if errors and lenient and isinstance(r, dict):
        errors = _warn_optional(r, errors)
    if errors:
        raise SystemExit(f"routing file {path} is bad: " + "; ".join(errors))
    r["repos"]["workspace"] = os.path.expanduser(r["repos"].get("workspace") or "~")
    return r


def active_path():
    """The active routing file path (SWARM_ROUTING/CRSS_HOME when default, else PATH)."""
    return _env_path() if PATH == _INIT_PATH else pathlib.Path(PATH)


def version(path=None):
    """sha256 hex of the routing config bytes at read time; None when the file cannot be read."""
    try: return hashlib.sha256(pathlib.Path(path or active_path()).read_bytes()).hexdigest()
    except OSError: return None


def load(path=None, strict=None):
    """The checked routing file: a bad live file falls back to its newest good backup (on stderr); strict or any other path raises."""
    base_path = active_path()
    target = base_path if path is None else path
    try:
        return _read(target, lenient=not strict and path is None)
    except (SystemExit, ValueError) as bad:
        if strict or pathlib.Path(target) != base_path:
            raise
        for b in sorted(base_path.parent.glob(base_path.stem + ".bak-*"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                r = _read(b)
            except (SystemExit, ValueError):
                continue
            print(f"{bad}; using {b.name}", file=sys.stderr)
            return r
        raise


_REBAL_SAVE = frozenset()   # lanes a rebalancer save is cutting: their cap_mult cuts below a lane's lower bound stay cut


@contextmanager
def rebal_save(lanes):
    """Mark these lanes' caps in the saves of this block as rebalancer cuts: a cut below the lane's lower bound while it backs off stays cut."""
    global _REBAL_SAVE
    _REBAL_SAVE = frozenset(lanes)
    try:
        yield
    finally:
        _REBAL_SAVE = frozenset()


def save_routing(mut, path=None):
    """Edit routing.json atomically (with a backup beside it), validating with load; the running service reloads within 10 s."""
    p = pathlib.Path(path) if path else _env_path()
    with open(p.with_suffix(".lock"), "w") as lock:   # the tuner, the tick and `swarm caps` all write this file
        fcntl.flock(lock, fcntl.LOCK_EX); r = json.loads(p.read_text()); mut(r)
        for k, v in (r.get("lanes") or {}).items():
            b = (r.get("bounds") or {}).get(k)
            if b and v.get("cap") and isinstance(v["cap"], int):
                old = v["cap"]
                hi = min(int(b[1]), old)   # the upper bound always binds; a hand edit keeps the lower one too
                cut = k in _REBAL_SAVE
                v["cap"] = hi if cut else max(int(b[0]), hi)
                if v["cap"] != old or (cut and old < int(b[0])):
                    why = "rebalancer cut kept below the lower bound" if cut and v["cap"] < int(b[0]) else "clamped to the lane bounds"
                    print(f"routing save {k}: cap {old}->{v['cap']} ({why} [{int(b[0])},{int(b[1])}])", file=sys.stderr)
        tmp = _tmp_write(p, json.dumps(r, indent=2))
        try:
            if errs := _validate_routing(json.loads(tmp.read_text())): raise SystemExit(f"{tmp}: invalid routing ({'; '.join(errs)})")
            p.with_suffix(f".bak-{time.strftime('%m%d%H%M%S')}").write_text(p.read_text()); os.replace(tmp, p)
        except BaseException:
            _unlink(tmp); raise
        for old in sorted(p.parent.glob(p.stem + ".bak-*"), key=lambda b: b.stat().st_mtime)[:-10]: old.unlink()


def _unlink(p):
    try: p.unlink()
    except OSError: pass


def write_atomic(target, data, mode=None, fsync_dir=False, prefix=None):
    """One shared atomic write: temp file beside the target, fsync, replace (dir fsync and mode on request)."""
    p = pathlib.Path(target)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=prefix if prefix is not None else f".{p.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data.encode() if isinstance(data, str) else data)
            fh.flush(); os.fsync(fh.fileno())
        if mode is not None: os.chmod(tmp, mode)
        os.replace(tmp, p)
        if fsync_dir:
            try:
                dfd = os.open(str(p.parent), os.O_RDONLY)
                try: os.fsync(dfd)
                finally: os.close(dfd)
            except OSError: pass
    finally:
        try: tmp.unlink()
        except OSError: pass
    return p


def _tmp_write(target, text):
    target = pathlib.Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text); fh.flush(); os.fsync(fh.fileno())
    except BaseException:
        try: os.unlink(tmp_name)
        except OSError: pass
        raise
    return pathlib.Path(tmp_name)


def save(path, cfg):
    """Validate then atomically write cfg beside path (temp file in the same dir + rename)."""
    errors = validate(cfg)
    if errors: raise ValueError("invalid config: " + "; ".join(errors))
    target = pathlib.Path(path); tmp = _tmp_write(target, json.dumps(cfg, indent=2, sort_keys=True) + "\n")
    try: os.replace(tmp, target)
    except BaseException:
        _unlink(tmp); raise


def tuning(R, key):
    """A tuning knob: routing.json tuning.<key>, else schedule/limits/tick.<key>, else TUNING_DEFAULTS[key]."""
    for bag in (R.get("tuning"), R.get("schedule"), R.get("limits"), R.get("tick")):
        if isinstance(bag, dict) and key in bag:
            return bag[key]
    return TUNING_DEFAULTS[key]


def hold_until(holds, lane, L=None, now=None):
    """Latest hold epoch for a lane: its own lane hold or its provider/gateway hold."""
    gw = (L or {}).get("gateway")
    return max(holds.get(lane, 0) or 0, holds.get(gw, 0) or 0 if gw and gw != lane else 0)


def lane_held(holds, lane, L=None, now=None):
    """True when a lane or its provider is held until after now."""
    return hold_until(holds, lane, L) > (time.time() if now is None else now)


_PASS_GIT_TTL = ContextVar("swarm_pass_git_ttl", default=0.0)   # >0 inside one landing pass: read-only repeats reuse the first answer
_PASS_GIT_ID = ContextVar("swarm_pass_git_id", default=None)   # one id per outermost pass: repeats from an older pass never reuse

_READONLY_MEMO = frozenset({"rev-list", "log", "for-each-ref", "merge-base", "cat-file", "cherry", "diff-tree", "reflog", "rev-parse"})
_REV_PARSE_SKIP = ("HEAD", "@", "--show-toplevel", "--absolute-git-dir", "--git-dir", "--path-format", "--show-superproject-working-tree")


def _git_cmd(args):
    """The git subcommand and its arguments after leading global options (including --no-optional-locks)."""
    toks = [str(x) for x in args]
    if toks and toks[0] == "git": toks = toks[1:]
    it = iter(toks)
    for x in it:
        if x in ("-c", "-C", "--git-dir", "--work-tree", "--namespace"): next(it, None); continue
        if not x.startswith("-"): return x, list(it)
    return "", []


def git_process(repo, *args, config=(), **kwargs):
    """Run git with captured output. Callers choose decoding, timeouts and failure handling."""
    cmd = ["git", *(x for c in config for x in ("-c", c)), "-C", str(repo), *args]
    pid = _PASS_GIT_ID.get()
    ttl = _PASS_GIT_TTL.get()
    if pid is not None and ttl > 0 and git_writes(args):
        GIT_CACHE.clear()   # a mutating call anywhere empties the read cache before it runs
        _forget_pass_refs(str(repo), args, "before")
    sub, rest = _git_cmd(args)
    memoable = pid is not None and ttl > 0 and kwargs.get("input") is None and kwargs.get("env") is None \
        and not kwargs.get("check") and sub in _READONLY_MEMO \
        and (sub != "reflog" or (rest and rest[0] == "show")) \
        and not (sub == "rev-parse" and any(str(x) in _REV_PARSE_SKIP for x in rest))
    if memoable:
        key = ("pass", pid, str(repo), tuple(str(a) for a in args), tuple(str(c) for c in config),
               bool(kwargs.get("text")), repr(kwargs.get("stderr")), kwargs.get("timeout"),
               repr(kwargs.get("errors")), repr(kwargs.get("encoding")), repr(kwargs.get("stdin")), repr(kwargs.get("cwd")))
        hit = GIT_CACHE.get(key)
        if hit is not None and time.time() - hit[0] <= ttl:
            return hit[1]
    try:
        done = subprocess.run(cmd, capture_output=True, **kwargs)
    except BaseException:
        if git_writes(args):
            GIT_CACHE.clear()
            _forget_pass_refs(str(repo), args, "after", 1)
        raise
    if git_writes(args):
        GIT_CACHE.clear()   # a write finished: reads a sibling thread cached during it must not outlive it
        _forget_pass_refs(str(repo), args, "after", done.returncode)
    if memoable and done.returncode != 124:
        GIT_CACHE[key] = (time.time(), done)
    return done


def git_writes(args):
    """True when this git argv mutates refs or worktrees: the subcommand after git and its options, branch flags included."""
    cmd, rest = _git_cmd(args)
    if cmd == "branch": return True   # creating one moves refs too: never answered from before it
    if cmd not in _GIT_WRITE_CMDS: return False
    if cmd == "worktree":
        sub = next((x for x in rest if not x.startswith("-")), None)
        if sub is None: return True   # no subcommand named: never answered from before it, as before
        return sub != "list"   # worktree list (and --porcelain) reads; add/remove/move/lock/unlock/prune/repair mutate
    if cmd == "symbolic-ref":
        pos = [x for x in rest if not x.startswith("-") and x != "--"]
        if "--delete" in rest or "-d" in rest: return True   # -d deletes a ref too: never answered from before it
        if not pos: return True   # usage error: never answered from before it, as before
        return len(pos) >= 2   # a read prints one ref's value; a write sets it
    return True


def git_clear_if_write(args):
    """A mutating git call anywhere in this process empties the shared read cache before it runs."""
    if git_writes(args):
        GIT_CACHE.clear()


FORGET_REPO = []   # core/landing/proof registers itself: a git write drops the repo from live pass views
def _forget_pass_refs(repo, args=None, phase=None, rc=0):
    for fn in FORGET_REPO:
        fn(repo, args, phase, rc)


def read_cached(p, default=""):
    """File bytes cached by stat: a rewritten or appended file (new mtime or size) re-reads, an unchanged one is free."""
    try: st = os.stat(p)
    except OSError: return default
    key = (str(p), st.st_mtime_ns, st.st_size)
    if (hit := _FILE_CACHE.get(key)) is not None: return hit
    try: text = pathlib.Path(p).read_text(errors="replace")
    except OSError: return default
    _FILE_CACHE[key] = text
    if len(_FILE_CACHE) > 4096: _FILE_CACHE.clear()
    return text


RULINGS = site_path("rulings")


def git_cached(tag, repo, args, call, ttl=30.0):
    """Run one git call once per process: identical read-only repeats reuse the first result within ttl seconds. A mutating
    call clears the whole cache before it runs, so later reads never see a pre-mutation result; timeouts and exceptions are not cached."""
    if git_writes(args):
        GIT_CACHE.clear()
        _forget_pass_refs(str(repo), args, "before")
        try: got = call()
        except BaseException:
            _forget_pass_refs(str(repo), args, "after", 1)
            raise
        rc = got[0] if isinstance(got, tuple) and got and isinstance(got[0], int) else 0
        _forget_pass_refs(str(repo), args, "after", rc)
        return got
    key = (tag, str(repo), tuple(args))
    if (hit := GIT_CACHE.get(key)) is not None and time.time() - hit[0] <= ttl: return hit[1]
    try: rc, value = call()
    except Exception:
        GIT_CACHE.pop(key, None)
        raise
    if rc != 124: GIT_CACHE[key] = (time.time(), (rc, value))
    return rc, value


def tail_bytes(path, limit=2048):
    """Read only the last limit bytes of a log (2 KB by default), without loading the whole file."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END); fh.seek(max(0, fh.tell() - limit))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def reexec_uv(script):
    """Run script in its own environment: a release's own .venv (never through `current`), else `uv run`; stay on python3 without uv or in a venv."""
    resolved = pathlib.Path(script).resolve(); root, env = resolved.parent, {**os.environ, "SWARM_UV_RUN": "1"}
    py = root / ".venv" / "bin" / "python"
    try:
        if (root / "STATE_ROOT").exists() and py.exists():
            if sys.prefix != str(root / ".venv"): os.execve(py, [str(py), str(resolved), *sys.argv[1:]], env)
            return
        if os.environ.get("SWARM_UV_RUN") or sys.prefix != sys.base_prefix or not shutil.which("uv"): return
        os.execvpe("uv", ["uv", "run", "--project", str(root), "--frozen", "--no-dev", "python", str(resolved), *sys.argv[1:]], env)
    except OSError: pass


def noop_ids():
    """Id prefixes of jobs that may end without a change: the swarm's own and site.noop_ok_prefixes."""
    return tuple(dict.fromkeys((*GENERATED_NOOP_IDS, *(_block("site").get("noop_ok_prefixes") or ()))))


NOOP_EXPECTED_KINDS = noop_ids()   # for the SQL views, fixed at start


def noop_expected(jid):
    """True for resolver/merge/maintenance/landing briefs whose no-diff ending is their answer, never a lane no-op."""
    return bool(jid) and jid.startswith(noop_ids())


ASK_REPORT_SUFFIXES = (".md", ".markdown", ".txt", ".rst")


def ask_report_written(jid, cwd="", start=None, changed=()):
    """True when a queued `ask-` job wrote a report: a changed/committed file, or a report file written in its own directory since start."""
    if not (jid or "").startswith("ask-"): return False
    if any(changed): return True
    if not cwd or start is None: return False
    try:
        return any(p.is_file() and p.stat().st_mtime >= start and p.suffix.lower() in ASK_REPORT_SUFFIXES
                   for p in pathlib.Path(cwd).iterdir())
    except OSError: return False


def report_only(jid="", text=""):
    """True for landing/read-only/report-only and conflict/rebase briefs whose no-change ending is the requested answer, never a lane no-op."""
    return bool((jid and jid.startswith(tuple(p for p in noop_ids() if p.startswith("land")))) or (text and (REPORT_ONLY_TEXT.search(text) or CONFLICT_OR_REBASE.search(text) or re.search(r"(?m)^run:", text))))


ALREADY_DONE_TEXT = re.compile(
    r"(?i)(?:\balready (?:on|in) (?:the )?(?:main|master|origin/main|head)\b"
    r"|\balready (?:exists?|present|matches?|implemented|applied|fixed|done|there)\b"
    r"|\b(?:existing|open) pr\b[^\n]{0,80}\b(?:already|matches?|has|carries|nothing new)\b"
    r"|\bnothing new (?:opened|created|needed|to (?:do|change|add|open|merge))\b"
    r"|\balready (?:integrated|merged|carry|carries)\b)")
NEGATED_ALREADY_DONE_TEXT = re.compile(
    r"(?i)(?:\b(?:not|never)\b(?:[^\S\n]+\w+){0,1}[^\S\n]*[-–]?[^\S\n]*already\b"
    r"|n't(?:[^\S\n]+\w+){0,1}[^\S\n]*[-–]?[^\S\n]*already\b"
    r"|\bno\s+(?:existing|open)\s+(?:fix|pr)\b(?:[^\S\n]+\w+){0,2}[^\S\n]+(?:already|match(?:es)?|has|carries|nothing new)\b"
    r"|\b(?:existing|open)\s+(?:pr|fix)\b(?:[^\S\n]+\w+){0,6}[^\S\n]+(?:not|never|n't)\b(?:[^\S\n]+\w+){0,1}[^\S\n]+(?:already|match(?:es)?|has|carries)\b)")
VERDICT_BRIEF_TEXT = re.compile(
    r"(?i)(read-only outside this worktree|change nothing and end with a verdict"
    r"|verdict (?:under|at most|of at most|in at most) \d+ lines|receipts that hold or fail"
    r"|verify the receipt is still on main|\bverdict\b[^\n]{0,15}\(?\s*max(?:imum)?\s+\d+\s+lines?"
    r"|first line\s+verdict:\s*land\s*\|\s*drop)")

_LINE_BUDGET = (r"(?:\b(?:at most|under|in at most|of at most|of|in|within|max(?:imum)?)\b[^\n]{0,15}(?:\d+|N)\s+lines?"
    r"|\(?\s*max(?:imum)?\s+(?:\d+|N)\s+lines?"
    r"|[:=]?\s*(?:<=|=<|≤)\s*(?:\d+|N)\s+lines?"
    r"|[:=]\s*(?:(?:at most|up to|within|max(?:imum)?)\s+)?(?:\d+|N)\s+lines?)\b")
REPORT_OUTPUT_ASK = re.compile(
    r"(?i)(?:\b(?:report|output|verdict)\b[^\n]{0,60}" + _LINE_BUDGET +
    r"|\b(?:final|answer|verdict|message|report|output)\b[^\n]{0,30}\bone line per (?:row|branch|item)\b)")
FINAL_MESSAGE_ASK = re.compile(r"(?i)\breport\b[^\n]{0,60}\bin\s+(?:your\s+)?final\s+(?:message|response)\b[^\n]{0,80}\bnot\s+in\s+a\s+(?:file|commit)\b")
LANDING_FINAL_REPORT = re.compile(r"(?i)\byou own landing\b|\bopened PR and head SHA\b")
VERDICT_OUTPUT_ASK = re.compile(r"(?i)\bverdict\b[^\n]{0,60}" + _LINE_BUDGET)
EXACT_LINES_ASK = re.compile(r"(?i)\bend\s+with\s+exactly\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+lines?\b")
COMMIT_GIVEN = re.compile(r"(?i)(?:\bcommit(?:ted)?\b[^\n]{0,40}(?:\b[0-9a-f]{7,40}\b|\breport\b|\w\.md\b)|\b(?:commit|sha)\s*[:=]\s*[0-9a-f]{7,})")
COMMIT_ASK = re.compile(r"(?im)(?:(?:^|[.;,:]\s+)(?:and\s+|then\s+)?|\b(?:and|then)\s+)commit\b(?!\s+(?:by|trailer|sha|hash|message)\b)")
NO_COMMIT_BRIEF = re.compile(r"(?i)(?:\bno commit(?:ted)?\b(?=\s*(?:[.;,]|$))|\b(?:do not|don't|never)\s+commit\b(?=\s*(?:[.;,]|$))|\bwithout\s+commit(?:ting)?\b)")
NEGATED_COMMIT = re.compile(r"(?i)(?:\b(?:could not|couldn't|cannot|can't|did not|didn't|failed to|unable to|not|never)\b[^\n]{0,25}\bcommit(?:ted)?\b|\bno commit(?:ted)?\b)")
CRASH_ENDING = re.compile(r"(?i)(?:\bcrashed\b|^\s*(?:error|fatal|traceback|exception)\s*:|\b(?:box|agent|job)\s+error\b|\b(?:timed|time)\s*out\b)", re.M)


VERDICT_GIVEN = re.compile(r"(?im)(?:\bverdict\b|^[^\w\n]*(?:holds?|regressed)\b)")


def _closing(text):
    """The last few non-blank lines of a job's final message, where its own outcome sits, not quoted earlier checks."""
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return "\n".join(lines[-3:])


_LINE_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def _line_count(word):
    return int(word) if word.isdigit() else _LINE_WORDS[word.lower()]


def verdict_answer(brief, log_text):
    """True when the brief's own contract ends in a verdict with nothing changed (receipt audit, regression check) and the
    job's last message gives one: that is the answer, not a lane no-op. An empty or crashed ending is not an answer."""
    if not VERDICT_BRIEF_TEXT.search(brief or "") or re.search(r"(?m)^Do these \d+ briefs in order", brief): return False   # a merged brief holds other jobs too
    final = "\n".join(l for l in (log_text or "").rsplit("\x1b[0m", 1)[-1][-6000:].splitlines() if not l.startswith("box-"))
    return bool(final) and not CRASH_ENDING.search(_closing(final)) and bool(VERDICT_GIVEN.search(final))


NOT_FOUND_TEXT = re.compile(r"(?i)\b(?:could\s*not find|couldn't find|cannot find|can't find|unable to find|blocked|no host data)\b")


def no_change_answer(log_text, jid="", brief=""):
    """True when the job's REPORT or final lines say the requested work is already present (already on main, exists,
    matches an existing PR) and nothing was missing: that no-change ending is the answer, not a lane no-op.
    Never for a rulings brief: there "already there" is one branch's reason, and rulings_done counts the rows."""
    if rulings_wanted(jid, brief): return False
    lines = [l for l in (log_text or "")[-6000:].splitlines() if l.strip() and not l.startswith("box-")]
    report = [l for l in lines if re.search(r"(?i)\breport\s*:", l)]
    probe = "\n".join(report if report else lines[-10:])
    return bool(ALREADY_DONE_TEXT.search(probe)) and not NOT_FOUND_TEXT.search(probe) and not NEGATED_ALREADY_DONE_TEXT.search(probe)


ALLOW_NOCHANGE_BRIEF = re.compile(
    r"(?i)(none changed: stop and report none|none: stop and report none|"
    r"if (?:it|the problem|a problem|nothing)[^.\n]{0,60}does not reproduce[^.\n]{0,60}change nothing|"
    r"Confirm the problem first[^.\n]{0,80}change nothing|"
    r"if nothing (?:is real|was found|is broken)[^.\n]{0,60}change nothing|"
    r"cannot be reproduced, say so and commit nothing|"
    r"already done or cannot be reproduced[^.\n]{0,40}commit nothing)")
NOCHANGE_REPORTED = re.compile(
    r"(?i)\b(nothing (?:was |has been |had been )?changed|no changes?(?: (?:were |was )?(?:made|needed))?|"
    r"none (?:changed|found|real)|could not reproduce|did not reproduce|does not reproduce|"
    r"no real (?:bug|defect|issue|problem)|nothing (?:real|to fix|to change|found|to do))\b")


def brief_allows_nochange(brief):
    """True when the brief's own contract allows a no-change ending when nothing real is found."""
    return bool(brief) and bool(ALLOW_NOCHANGE_BRIEF.search(brief))


def nochange_reported(log_text):
    """True when the job's REPORT (or last lines) reports the no-change its brief allows: nothing changed, none found."""
    lines = [l for l in (log_text or "")[-6000:].splitlines() if l.strip() and not l.startswith("box-")]
    report = [l for l in lines if re.search(r"(?i)\breport\s*:", l)]
    probe = "\n".join(report if report else lines[-10:])
    return bool(NOCHANGE_REPORTED.search(probe))


def allow_nochange_answered(brief, log_text=""):
    """True when the brief allows no change and the job reports exactly that: the report is the valid result."""
    return brief_allows_nochange(brief) and nochange_reported(log_text)


def output_answer(brief, log_text=""):
    """True when a brief's explicit answer contract was delivered: a bounded report/verdict, an exact-line answer or a
    final-message operational report is the answer, not a lane no-op. An empty, failed or crashed ending is not an answer."""
    brief = brief or ""
    exact = EXACT_LINES_ASK.search(brief)
    final_report = FINAL_MESSAGE_ASK.search(brief)
    if not (exact or final_report or REPORT_OUTPUT_ASK.search(brief)): return False
    if verdict_answer(brief, log_text): return True
    final = "\n".join(l for l in (log_text or "").rsplit("\x1b[0m", 1)[-1][-6000:].splitlines() if l.strip() and not l.startswith("box-"))
    if not final or CRASH_ENDING.search(_closing(final)): return False
    lines = final.splitlines()
    commit_required = bool(COMMIT_ASK.search(brief)) and not bool(NO_COMMIT_BRIEF.search(brief)) and not (final_report and LANDING_FINAL_REPORT.search(brief))
    commit_given = bool(COMMIT_GIVEN.search(final))   # positive commit evidence stands; an excluded artifact "not committed" is not a failed job commit
    if commit_required and not commit_given: return False
    if exact: return len(lines) >= _line_count(exact[1])
    if final_report: return len(lines) >= 2
    if commit_given: return True
    return bool(len(lines) >= 2 and (NO_COMMIT_BRIEF.search(brief) or VERDICT_OUTPUT_ASK.search(brief)))


def rulings_wanted(jid, brief):
    """How many branches a brief asks a ruling for (it says "one row per branch, all N", or names a rulings/*.tsv file and lists the branches); 0 for any other brief."""
    m = re.search(r"one row per branch, all (\d+)", brief or "")
    if m: return int(m[1])
    return len(re.findall(r"^- \S+ [0-9a-f]{7,40}\b", brief, re.M)) if re.search(r"/rulings/[\w.-]+\.tsv", brief or "") else 0


def rulings_done(jid, brief, log_text="", rulings_dir=None):
    """True when such a brief returned a ruling row for every branch it names, in its RULINGS file or log TSV block."""
    brief = brief or ""
    if not (want := rulings_wanted(jid, brief)): return False
    named = re.search(r"/rulings/([\w.-]+\.tsv)", brief)   # the file name can differ from the id (case, a redo of an earlier batch)
    key = 2 if "repo<TAB>branch" in brief else 1   # the columns that name the branch
    p = (pathlib.Path(rulings_dir) if rulings_dir else RULINGS) / (named[1] if named else re.sub(r"(?:-r\d+|-cont|-retry|-rq)+$", "", jid) + ".tsv")
    try: file_text = p.read_text(errors="replace")
    except OSError: file_text = ""
    blocks = re.findall(r"^TSV-BEGIN[ \t]*\r?\n(.*?)^TSV-END[ \t]*\r?$", log_text or "", re.M | re.S)
    rows = "\n".join([file_text, *blocks]).splitlines()
    return len({tuple(l.split("\t")[:key]) for l in rows if l.count("\t") >= 2 and not l.lower().startswith(("branch\t", "repo\t"))}) >= want


FAST_NOWORK_S = 30      # a no_work this fast never really tried: it spends no lane attempt
FAST_NOWORK_BOUNCE = 2   # free bounces per base before the lane spends attempts again

def fast_nowork_row(c):
    """True for a no_work STATUS row that ended in under FAST_NOWORK_S: too fast to have tried."""
    return len(c) > 5 and c[3] == "no_work" and re.match(r"^(\d+)s$", c[5] or "") and int(c[5][:-1]) < FAST_NOWORK_S

def failed_attempt(c):
    """Restart kills, fast no_work and gate failures (which get one check retry) do not spend a lane attempt."""
    if fast_nowork_row(c): return False
    return len(c) > 3 and (c[3].startswith("fail") or c[3] in ("noop", "no_work")) and not re.search(r"rc=-(9|15)\b", c[3]) \
        and not re.match(r"fail (?:missing_output|stale_output|check_failed|blocked)\b", c[3])


def retry_lane(conf, lane, tried=()):
    """A different build lane for a one-time -rq retry: a lane marked strong first, else the next lane in build order; skips lane and tried."""
    order = build_order(conf)
    cands = [x for x in order if x not in {lane, *tried}]
    return pick_retry(conf, lane, order, cands)


def build_order(conf):
    """The build lanes in the order they are tried."""
    lanes = conf.get("lanes") or {}
    return [x for x in ((conf.get("kinds") or {}).get("build") or list(lanes)) if x in lanes]


def pick_retry(conf, lane, order, cands):
    """The candidate a second try goes to: a lane marked strong, else the next one after lane in order."""
    lanes = conf.get("lanes") or {}
    if strong := next((x for x in cands if isinstance(lanes[x], dict) and lanes[x].get("strong")), None): return strong
    if lane in order:
        i = order.index(lane)
        if nxt := next((x for x in order[i + 1:] + order[:i] if x in cands), None): return nxt
    return cands[0] if cands else None


def retry_brief(text, new_lane, prev_lane):
    """Brief text for a -rq retry: lane header pinned to new_lane, one evidence line added."""
    out = re.sub(r"(?m)^lane:.*$", f"lane: {new_lane}", text, count=1)
    line = NOOP_RETRY_LINE.format(lane=prev_lane)
    if line not in out:
        out = out.rstrip("\n") + "\n" + line + "\n"
    return out


def _section(cfg, key, name):
    section = cfg.get(key) if isinstance(cfg, dict) else None
    return section.get(name) if isinstance(section, dict) else None


def lane(cfg, lane_id):
    """The config object for one lane, or None when absent."""
    return _section(cfg, "lanes", lane_id)


def unowned(cfg=None):
    """Names in repos.unowned: code with no live owner, which nothing builds, tests, lands or counts. No cfg: the live file, or none when it cannot be read."""
    if cfg is None:
        try: cfg = load()
        except (Exception, SystemExit): return set()
    return set((cfg.get("repos") or {}).get("unowned") or [])


def repo(cfg, repo_name):
    """The config entry for one repo, or None when absent."""
    return _section(cfg, "repos", repo_name)

def _tier_entries(L):
    """All attempt entries in a lane's `tiers` config, high and normal, in order (config-driven priority tiers)."""
    t = L.get("tiers")
    if not isinstance(t, dict): return []
    out = []
    for key in ("high", "standard", "normal", "default"):
        raw = t.get(key)
        if isinstance(raw, dict): raw = [raw]
        if isinstance(raw, list): out.extend(a for a in raw if isinstance(a, (str, dict)))
    return out

def _git_rc(repo, *a, timeout=600):
    """(returncode, stdout+stderr stripped) of one git command; (124, message) when it cannot run."""
    try: r = git_process(repo, *a, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired): return 124, "git unavailable or timed out"
    return r.returncode, (r.stdout + r.stderr).strip()


def _origin_default(repo):
    rc, out = _git_rc(repo, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
    if rc == 0 and out: return out
    for b in ("main", "master"):
        rc, _ = _git_rc(repo, "rev-parse", "--verify", "-q", f"origin/{b}")
        if rc == 0: return f"origin/{b}"
    return ""


def default_branch(repo, pr_only=False):
    """The repo's default branch tip. For a PR-only repo (landing.pr_only) always origin's default: local main there can be ahead
    of origin with commits that must not travel. Otherwise origin's default when local main/master is behind it (repos landed by PR),
    else local main/master when present, else origin/HEAD, else HEAD."""
    ref = _origin_default(repo)
    name = ref.removeprefix("origin/") if ref else ""
    local = next((b for b in (name, "main", "master") if b and _git_rc(repo, "rev-parse", "--verify", "-q", "refs/heads/" + b)[0] == 0), "")
    if ref and (pr_only or (local and _git_rc(repo, "merge-base", "--is-ancestor", local, ref)[0] == 0
                           and _git_rc(repo, "rev-parse", local)[1] != _git_rc(repo, "rev-parse", ref)[1])):
        return ref
    rc, head = _git_rc(repo, "symbolic-ref", "--short", "-q", "HEAD")
    return local or ref or (head if rc == 0 else "") or "HEAD"
