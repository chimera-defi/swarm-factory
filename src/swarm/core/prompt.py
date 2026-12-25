"""Prompt frames: short front/end text wrapped around each brief by kind, so cheap models do better work.

Config: frames.json (defaults, read at start) merged with the config's `frames` key ({kind: {head, tail, name, version, measure, next}},
master switch `frames.enabled`, `frames.ab`). A brief header `frame: none` opts out, `frame: NAME` picks a frame by name or kind.
Optional `next` is an A/B candidate ({head, tail, version, share}); jobs split by a salted job-id hash and the arm name carries the
version. Top-level `templates` holds the same shape for non-frame prompt slots (job_tail, RV_ASK, rebuild_move). Injection happens
at prompt-build time only; the queued brief file is never rewritten."""
import hashlib, json, os, pathlib, re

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
    return {"enabled": rt.get("enabled", base.get("enabled", True)), "ab": rt.get("ab", base.get("ab")),
            "off_lanes": rt.get("off_lanes", base.get("off_lanes")) or [],
            "frames": _merge(kb, kr), "templates": _merge(tb, tr)}


SALT = ":frame-version"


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


def ds_flash(L):
    """True when the lane serves DeepSeek V4.1 Flash: its model, fast model, models list or boost router names it (astra counts)."""
    if not isinstance(L, dict):
        return False
    ms = L.get("models")
    cands = [L.get("model"), L.get("fast_model"), *(ms if isinstance(ms, (list, tuple)) else [ms]),
             (L.get("boost") or {}).get("model") if isinstance(L.get("boost"), dict) else None]
    for c in cands:
        s = str(c or "").rstrip("/").rsplit("/", 1)[-1].lower()
        if s and s != "auto" and "deepseek" in s and DS41.search(s) and "flash" in s:
            return True
    return False


def good_arm(tid):
    """True when this job id hash puts a DeepSeek build job in the build-good arm; half and half, stable across -cont/-retry/-rq chains."""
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


def wrap(task_id, brief, kind, lane, L=None, opts=None):
    """(framed brief, frame lever name or None) at prompt-build time. Never rewrites the brief file."""
    c = conf()
    if not c.get("enabled", True):
        return brief, None
    over = (opts or {}).get("frame")
    if over == "none":
        return brief, None
    if not over and lane in c["off_lanes"]:
        return brief, None
    fr = frame_of(kind, over) if over else frame_of(kind)
    if not fr:
        return brief, None
    k = KIND_OF.get(kind, kind)
    if not over and k == "build" and ds_flash(L):
        good = build_good_frame(c)
        if good and good_arm(task_id) and not already(brief, (c.get("frames") or {}).get("build") or {}):
            fr = (good, good.get("name") or "build-good")
    frame, name = fr
    if variant_set(L, opts):
        return brief, None
    frame = _pick_next(task_id, frame, lane, kind, brief, opts)
    name = _versioned(frame.get("name") or name, frame.get("version"))
    if already(brief, frame):
        return brief, None
    if not ab_on(task_id, c.get("ab")):
        return brief, None
    return apply(brief, frame), name
