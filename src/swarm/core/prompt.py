"""Prompt frames: short front/end text wrapped around each brief by kind, so cheap models do better work.

Config: frames.json (defaults, read at start) merged with the config's `frames` key ({kind: {head, tail, name, version, measure, next}},
master switch `frames.enabled`, `frames.ab`). A brief header `frame: none` opts out, `frame: NAME` picks a frame by name or kind.
Optional `next` is an A/B candidate ({head, tail, version, share}); jobs split by a salted job-id hash and the arm name carries the
version. Top-level `templates` holds the same shape for non-frame prompt slots (job_tail, RV_ASK, rebuild_move). Injection happens
at prompt-build time only; the queued brief file is never rewritten."""
import ast, hashlib, json, os, pathlib, re, subprocess

from swarm.core import config as _config
from swarm.core.paths import CHAIN, CODE, ROOT  # noqa: F401

PATH = pathlib.Path(os.environ.get("SWARM_FRAMES") or CODE / "frames.json")
KIND_OF = {"review": "rv", "scan": "scan", "plan": "plan", "build": "build"}   # telemetry.brief_type -> frame kind


def _merge(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(out.get(k), dict) and isinstance(v, dict) else v
    return out


def conf():
    """Defaults merged with config's frames key; re-read when either file changed (hot reload, no restart)."""
    try:
        base = json.loads(PATH.read_text()) if PATH.exists() else {}
    except (OSError, ValueError):
        base = {}
    try:
        whole = _config.load()
    except (Exception, SystemExit):
        whole = {}
    whole = whole if isinstance(whole, dict) else {}
    rt = whole.get("frames") if isinstance(whole.get("frames"), dict) else {}
    kinds = lambda d: d.get("frames") if isinstance(d.get("frames"), dict) else {k: v for k, v in d.items() if isinstance(v, dict) and k != "templates"}
    kb, kr = kinds(base), kinds(rt)
    tb = base.get("templates") if isinstance(base.get("templates"), dict) else {}
    tr = _merge(rt.get("templates") if isinstance(rt.get("templates"), dict) else {},
                whole.get("templates") if isinstance(whole.get("templates"), dict) else {})
    dl = rt.get("deepseek_line", base.get("deepseek_line"))
    if isinstance(dl, dict): dl = dl.get("text", "") if dl.get("enabled", True) else ""
    return {"enabled": rt.get("enabled", base.get("enabled", True)), "ab": rt.get("ab", base.get("ab")),
            "off_lanes": rt.get("off_lanes", base.get("off_lanes")) or [],
            "build_good": rt.get("build_good", base.get("build_good", True)),
            "context_pack": rt.get("context_pack", base.get("context_pack", True)),
            "deepseek_line": str(dl or "") if dl is not False and dl is not None else "",
            "frames": _merge(kb, kr), "templates": _merge(tb, tr)}


SALT = ":frame-version"
PACK_SALT = ":974-pack"          # lever 5: salted arm for the DeepSeek build context pack
PACK_SHARE = 0.5                 # half the DeepSeek build jobs get the pack
PACK_TOKENS = 1500               # cap, at the usual ~4 characters per token
PACK_CHARS = PACK_TOKENS * 4


def _versioned(name, version):
    """Frame/template arm name including its version when one is set (build-frame@2), else unchanged."""
    if not version: return name
    return name if str(name).endswith(f"@{version}") else f"{name}@{version}"


def _eligible(entry, lane, kind, task_id, text=""):
    """Lane/kind/id/required-text gate of a frame or template entry; absent keys do not restrict."""
    if entry.get("lanes") and lane not in entry["lanes"]: return False
    if entry.get("kinds") and kind not in entry["kinds"]: return False
    base = CHAIN.sub("", str(task_id or ""))
    if entry.get("ids") and not base.startswith(tuple(entry["ids"])): return False
    if req := entry.get("requires"):
        if " ".join(str(req).split()) not in " ".join(str(text or "").split()): return False
    return True


def _pick_next(task_id, frame, lane=None, kind=None, brief="", opts=None):
    """The base frame or its configured next candidate for this job id (salted hash, stable across chains)."""
    nxt = frame.get("next")
    if not isinstance(nxt, dict) or not _eligible(nxt, lane, kind, task_id, brief):
        return frame
    share = nxt.get("share", frame.get("share", 0.5))
    if not _hash_arm(task_id, share, SALT):
        return frame
    cand = {**frame, **{k: v for k, v in nxt.items() if k in ("head", "tail", "version")}}
    return cand


def template(task_id, slot, base_text, lane=None, kind=None):
    """(text, arm name) for a non-frame prompt slot; arm carries the version, or None when the slot does not apply here."""
    c = conf()
    t = (c.get("templates") or {}).get(slot) or (c.get("frames") or {}).get(slot)
    if not isinstance(t, dict):
        return base_text, None
    if not _eligible(t, lane, kind, task_id, base_text):
        return base_text, None
    if t.get("head") or t.get("tail"):
        base_text = apply(base_text, t)
    name = t.get("name") or slot
    nxt = t.get("next") if isinstance(t.get("next"), dict) else None
    if nxt and _eligible(nxt, lane, kind, task_id, base_text) and _hash_arm(task_id, nxt.get("share", t.get("share", 0.5)), SALT):
        cand = nxt.get("tail") or nxt.get("head") or ""
        blob = " ".join(str(base_text or "").split())
        if cand and " ".join(cand.split()) not in blob:
            if nxt.get("append", t.get("append")):
                base_text = str(base_text).rstrip("\n") + "\n" + cand.strip() + "\n"
            else:
                base_text = apply(base_text, {**t, **{k: v for k, v in nxt.items() if k in ("head", "tail")}})
            return base_text, _versioned(name, nxt.get("version", t.get("version")))
    return base_text, _versioned(name, t.get("version"))


def _find_frame(want, c=None):
    """(frame dict, lever name) whose key or configured name is want."""
    for k, v in (c or conf()).get("frames", {}).items():
        if isinstance(v, dict) and (v.get("name") == want or k == want):
            return v, v.get("name") or k
    return None


def frame_of(kind, name=None):
    """(frame dict, its lever name) for a brief kind, or a frame picked by name or kind key; None when unknown."""
    c = conf()
    fr = c.get("frames", {})
    if name and name != "none":
        return _find_frame(name, c)
    k = KIND_OF.get(kind, kind)
    v = fr.get(k) or (fr.get("scanplan") if k in ("scan", "plan") else None)
    if isinstance(v, dict) and (v.get("head") or v.get("tail")):
        return v, v.get("name") or k
    return None


def _hash_arm(tid, share, salt=""):
    """Stable hash arm for a job id chain; share None/1 means on, 0 means off."""
    if share is None or share >= 1:
        return True
    if share <= 0:
        return False
    tid = CHAIN.sub("", str(tid))
    h = int(hashlib.md5((tid + salt).encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return h < float(share)


def ab_on(tid, ab=None):
    """True when job id hash lands in the frames ab share (0.5 = half the jobs, by id so retries keep their arm)."""
    if ab is None:
        ab = conf().get("ab")
    return _hash_arm(tid, ab)


def already(brief, frame):
    """True when the brief already carries this frame's head or tail text (never inject twice)."""
    b = " ".join((brief or "").split())
    for part in ("head", "tail"):
        t = " ".join((frame.get(part) or "").split())
        if t and t in b:
            return True
    return False


DS41 = re.compile(r"v4(\.|-|p)1")


def _tier_entries(L):
    """All attempt entries in a lane's `tiers` config, high and normal, in order."""
    t = L.get("tiers")
    if not isinstance(t, dict):
        return []
    out = []
    for key in ("high", "standard", "normal", "default"):
        raw = t.get(key)
        if isinstance(raw, dict):
            raw = [raw]
        if isinstance(raw, list):
            out.extend(a for a in raw if isinstance(a, (str, dict)))
    return out


def _lane_models(L):
    """Lower-cased model basenames a lane config names: every model-bearing key, so DeepSeek detection covers every model the lane may run."""
    if not isinstance(L, dict):
        return []
    cands = []
    for k, v in L.items():
        if k == "model" or k.endswith("_model"):      # model, fast_model, light_model, <speed>_model, trailer_by_model ids
            cands += list(v) if isinstance(v, dict) else ([*v] if isinstance(v, (list, tuple)) else [v])
        elif k == "models":
            cands += [*v] if isinstance(v, (list, tuple)) else [v]
    b = L.get("boost")
    if isinstance(b, dict) and b.get("model"):
        cands.append(b["model"])
    for a in _tier_entries(L):
        cands.append(a if isinstance(a, str) else (a or {}).get("model"))
    out = []
    for c in cands:
        s = str(c or "").rstrip("/").rsplit("/", 1)[-1].lower()
        if s and s != "auto":
            out.append(s)
    return out


def ds_flash(L):
    """True when the lane serves DeepSeek V4.1 Flash: its model, fast model, models list or boost router names it (astra counts)."""
    return any("deepseek" in s and DS41.search(s) and "flash" in s for s in _lane_models(L))


def deepseek(L):
    """True when the lane serves any DeepSeek model."""
    return any("deepseek" in s for s in _lane_models(L))


PACK_PATH = re.compile(r"[\w./-]+\.(?:py|pyi|js|jsx|ts|tsx|mjs|cjs|go|rs|rb|java|kt|kts|cs|c|h|cc|cpp|hpp|sh|md|toml|json|yaml|yml|txt|sql|proto|css|html)\b")
PACK_PY_SYMBOL = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)", re.M)
PACK_JS_SYMBOL = re.compile(r"^(?:export\s+)?(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)", re.M)
PACK_JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")


def _pack_layout(cwd):
    """The top-level entries of cwd, directories marked with a trailing slash, hidden entries skipped."""
    try:
        names = sorted(os.listdir(cwd))
    except OSError:
        return []
    return [n + ("/" if os.path.isdir(os.path.join(cwd, n)) else "") for n in names if not n.startswith(".")][:40]


def _pack_test_command(cwd):
    """The repo's own test command when it states one: package.json scripts.test, a Makefile test target, or a pytest/uv project."""
    pj = pathlib.Path(cwd) / "package.json"
    if pj.is_file():
        try:
            t = (json.loads(pj.read_text()).get("scripts") or {}).get("test")
            if t:
                return f"npm test  ({t})"
        except (OSError, ValueError):
            pass
    mk = pathlib.Path(cwd) / "Makefile"
    if mk.is_file():
        try:
            if re.search(r"(?m)^test\s*:", mk.read_text(errors="replace")):
                return "make test"
        except OSError:
            pass
    if (pathlib.Path(cwd) / "pyproject.toml").is_file() or (pathlib.Path(cwd) / "tests").is_dir():
        return "uv run -q pytest -q"
    return ""


def _pack_files(brief, cwd):
    """Relative paths the brief names that exist inside cwd (never an absolute or escaping path), in first-seen order."""
    out, root = [], os.path.realpath(cwd)
    for raw in PACK_PATH.findall(brief or ""):
        rel = raw.strip("`'\",;:()[]")
        if not rel or os.path.isabs(rel) or ".." in pathlib.PurePath(rel).parts or rel in out:
            continue
        full = os.path.realpath(os.path.join(cwd, rel))
        if (full == root or full.startswith(root + os.sep)) and os.path.isfile(full):
            out.append(rel)
    return out[:10]


def _pack_symbols(cwd, rel):
    """The file's main (top-level) symbols: def/class names for Python, function/class/const names for JS/TS."""
    p = os.path.join(cwd, rel)
    try:
        text = pathlib.Path(p).read_text(errors="replace")
    except OSError:
        return []
    if rel.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        return [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))][:20]
    rx = PACK_JS_SYMBOL if rel.endswith(PACK_JS_EXT) else PACK_PY_SYMBOL
    return [m.group(1) for m in rx.finditer(text)][:20]


def _pack_subjects(cwd, rels):
    """The last five commit subjects touching rels, newest first."""
    if not rels:
        return []
    try:
        r = subprocess.run(["git", "-C", cwd, "log", "-5", "--format=%s", "--", *rels],
                           capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    return [l.strip() for l in r.stdout.splitlines() if l.strip()][:5]


def context_pack(brief, cwd):
    """Lever 5: a bounded repo context pack for a DeepSeek build job, built from cwd with no model call: the top-level
    layout, the repo's test command, files the brief names with their main symbols, and the last five commit subjects
    touching them. '' when cwd is unusable; content never leaves the job's own repo."""
    if not cwd or not os.path.isdir(cwd):
        return ""
    lines = ["REPO CONTEXT (read from the repo; the brief above is the task):"]
    if layout := _pack_layout(cwd):
        lines.append("Top level: " + "  ".join(layout))
    if cmd := _pack_test_command(cwd):
        lines.append(f"Test command: {cmd}")
    rels = _pack_files(brief, cwd)
    for rel in rels:
        syms = _pack_symbols(cwd, rel)
        lines.append(f"- {rel}: " + (", ".join(syms) if syms else "(no top-level symbols)"))
    subs = _pack_subjects(cwd, rels)
    if subs:
        lines.append("Recent commits touching those files: " + " | ".join(subs))
    return "\n".join(lines)[:PACK_CHARS]


def good_arm(tid):
    """True when this job id hash puts a framed build job in the build-good arm; half and half, stable across -cont/-retry/-rq chains."""
    return _hash_arm(tid, 0.5, ":build-good")


def build_good_frame(c):
    """The build-good frame dict when configured (key build-good), else None."""
    v = (c.get("frames") or {}).get("build-good")
    return v if isinstance(v, dict) else None


def variant_set(L, opts):
    """True when this job already runs a speed variant that sets reasoning."""
    L, opts = L or {}, opts or {}
    sp = opts.get("speed", "")
    return bool(L.get("variant") or opts.get("variant") or (sp and L.get(f"{sp}_variant")) or (L.get("boost") or {}).get("variant"))


def apply(text, fr):
    """Wrap prompt text with a resolved frame's head/tail; fr is a frame dict, its lever name or kind; None/unknown leaves text alone."""
    if isinstance(fr, str):
        fr = (_find_frame(fr) or (None, None))[0]
    if not isinstance(fr, dict):
        return text
    head, tail = (fr.get("head") or "").strip(), (fr.get("tail") or "").strip()
    if already(text, fr):
        return text
    out = text
    if head:
        out = head + "\n\n" + out
    if tail:
        out = out.rstrip("\n") + "\n\n" + tail + "\n"
    return out


def _deepseek_line(c, text):
    """Append the configured DeepSeek line once when the text does not already carry it."""
    line = " ".join((c.get("deepseek_line") or "").split())
    if not line: return text
    if line in " ".join((text or "").split()): return text
    return line + "\n\n" + str(text)


REQ_UPDATE = "If this repo has REQUIREMENTS.md, update it in the same branch: add or change the row for this change (where, proof and state)."


def _has_requirements(cwd):
    """True when cwd, its worktree top or the owning checkout keeps REQUIREMENTS.md (a worktree may lack a doc main has)."""
    if not cwd or not os.path.isdir(cwd): return False
    seen = set()
    def has(d):
        if not d: return False
        d = os.path.abspath(os.path.expanduser(str(d)))
        if d in seen: return False
        seen.add(d)
        return os.path.isfile(os.path.join(d, "REQUIREMENTS.md"))
    if has(cwd): return True
    try:
        run = lambda *a: subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL).stdout.strip()
        if has(run("rev-parse", "--show-toplevel")): return True
        common = run("rev-parse", "--path-format=absolute", "--git-common-dir")
        if common and (has(common) or has(os.path.dirname(common))): return True
    except (OSError, subprocess.SubprocessError): pass
    return False


def requirements_note(brief, cwd=None):
    """The update-in-same-branch line for a build brief whose repo keeps REQUIREMENTS.md, else ''."""
    if cwd is None:
        m = re.search(r"(?m)^cwd:[ \t]*(.+?)[ \t]*$", brief or "")
        if not m: return ""
        cwd = os.path.expanduser(m[1].strip())
    return REQ_UPDATE if _has_requirements(cwd) else ""


def _with_requirements(out, brief, kind, cwd=None):
    note = requirements_note(brief, cwd) if kind == "build" else ""
    return out if not note or note in out else out.rstrip("\n") + "\n" + note + "\n"


def wrap(task_id, brief, kind, lane, L=None, opts=None, cwd=None):
    """(framed brief, frame lever name or None) at prompt-build time. Never rewrites the brief file."""
    c = conf()
    over = (opts or {}).get("frame")
    if not c.get("enabled", True) or over == "none":
        return _with_requirements(brief, brief, kind, cwd), None
    out, name = brief, None
    fr = None if (not over and lane in c["off_lanes"]) else (frame_of(kind, over) if over else frame_of(kind))
    if fr:
        k = KIND_OF.get(kind, kind)
        if not over and k == "build" and c.get("build_good", True):
            good = build_good_frame(c)
            if good and good_arm(task_id) and not already(brief, (c.get("frames") or {}).get("build") or {}):
                fr = (good, good.get("name") or "build-good")
        frame, fname = fr
        if not variant_set(L, opts):
            frame = _pick_next(task_id, frame, lane, kind, brief, opts)
            fname = _versioned(frame.get("name") or fname, frame.get("version"))
            if not already(brief, frame) and ab_on(task_id, c.get("ab")):
                out, name = apply(brief, frame), fname
    out = _with_requirements(out, brief, kind, cwd)
    if deepseek(L):
        out = _deepseek_line(c, out)
    if kind == "build" and c.get("context_pack", True) and deepseek(L) and _hash_arm(task_id, PACK_SHARE, PACK_SALT):
        pack = context_pack(brief, cwd)
        if pack and pack not in out:
            out = out.rstrip("\n") + "\n\n" + pack + "\n"   # after the brief, so the cached prefix stays stable
    return out, name
