"""One chunking, overlap and bundle path for reviews, rebases and conflict fixes: group queued briefs, fold or publish the batch, undo it."""
import logging
import os, pathlib, re, subprocess, tempfile, time
from swarm.core import brief as _cbrief
from swarm.core import history, settings, state_store as _store
from swarm.core.landing import state as lstate
from swarm.core.paths import tool

FILL_KINDS = {"hunt", "gaps", "docs", "audit", "sec", "perf", "edge", "lint", "cover", "docs2", "slim"}
CARRY = {"cwd", "lane", "by", "pri", "priority", "tier", "review", "paths", "parallel"}


def chunks(items,n,keep_lone=False):
  """Groups of at most n; a lone final leftover joins the previous group unless keep_lone."""
  if len(items)<2:return[]
  cs=[list(items[i:i+n])for i in range(0,len(items),n)]
  if not keep_lone and len(cs)>1 and len(cs[-1])==1:cs[-2].extend(cs.pop())
  return cs
def rv_chunks(items,n=4):
  """Groups of 2-4 in queue order; a single leftover joins the group before it."""
  if len(items)<2:return[]
  sizes=[n]*(len(items)//n)+([len(items)%n]if len(items)%n else[])
  if sizes and sizes[-1]==1:sizes[-2]-=1;sizes[-1]=2
  out,i=[],0
  for s in sizes:
    if s>=2:out.append(items[i:i+s])
    i+=s
  return out
def overlap_parts(items,keys):
  """Connected groups of items sharing any key from keys(item); an item with no keys stays alone."""
  parts=[]
  for it in items:
    ks=keys(it)
    hit=[c for c in parts if any(keys(x)&ks for x in c)]if ks else[]
    if not hit:parts.append([it]);continue
    hit[0].append(it)
    for c in hit[1:]:hit[0].extend(c);parts.remove(c)
  return parts
def rbb_text(cwd, chunk, ids=(), review="none"):
    """The rebase-bundle brief: the branches in order, each with its own commit and REPORT line."""
    repo = pathlib.Path(cwd).name
    lines = "\n".join(f"{k}. {b} onto {m}" for k, (b, m) in enumerate(chunk, 1))
    return (
        f"cwd: {cwd}\nlane: any\nreview: {review}\n"
        f"resolve {len(chunk)} branch conflicts in {repo} one after another, keep both intents, run the repo's tests after each\n"
        f"Members: {', '.join(ids)}.\nReceipts: originals in queue-merged/INDEX.tsv; one REPORT line per branch.\n"
        f"Branches, in order:\n{lines}\n"
        "For each branch in that order, with a fresh main each time: on your worktree rebase it onto main, resolve every conflict keeping both sides' intent, "
        "run the repo's tests and commit one commit per branch. Reuse what you learned about the repo from the earlier branches. "
        "If one branch still fails after an honest attempt, say why, leave it out and carry on. Do not force-push or reset --hard.\n"
        "Last lines: one REPORT line per branch: branch, sha, files resolved, test result.\n"
    )


def record_dropped_rb(root, repo_id, tips):
    """A dropped resolver's branch tips, so the train does not queue the same conflict again."""
    root = pathlib.Path(root)
    with lstate.try_lock(root / ".train.lock", wait=True) as _lock:
        state = lstate.json_read(root / "train.json", {})
        receipts = state.setdefault("dropped_rb", {})
        receipts.update({repo_id + "\0" + br: tip for br, tip in tips.items() if tip})
        _store.record_train(root, state)
        lstate.json_write(root / "train.json", state)


def ready_names(root):
    """Repo names and paths with a READY row on the landing board."""
    try:
        rows = [l.split("\t") for l in (root / "LAND_READY.tsv").read_text(errors="replace").splitlines()]
    except OSError:
        return set()
    return {x for c in rows if len(c) > 5 and c[5].strip() == "READY" for x in (c[0].strip(), pathlib.Path(c[0].strip()).name)}


def _prio(p, rm):
    try:
        return int(rm.priority_of(p))
    except Exception:
        return 5


def _is_owner(stem):
    if stem.startswith(("rb-", "rbb-", "res-", "resb-", "req-", "rv-", "rv2-", "split-", "probe-", "surge-", "bundle-", "hamster-rv")):
        return False
    return stem.split("-", 1)[0] not in FILL_KINDS


def _mtime(p):
    try:
        return p.stat().st_mtime
    except OSError:
        return 0


def _owner_value(owners):
    vals = list(dict.fromkeys((o or "unknown") for o in owners))
    return "unknown" if not vals else vals[0] if len(vals) == 1 else "mixed"


def _owner_full(tid="", text="", body=""):
    t, b = text or "", body or ""
    region = t[: max(0, len(t) - len(b))] + b[:500]
    if owner := history.owner_part(m[1] if (m := history.BY_RE.search(region)) else ""):
        return owner
    if (m := history.SOURCE_RE.search(region)) and (owner := history.owner_part(m[1])):
        return owner
    return m[1].lower() if (m := re.match(r"([A-Za-z][A-Za-z0-9_]*)-", tid or "")) else "unknown"


def _add(root, bid, text, sw):
    exe = tool("swarm", root)
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d) / f"{bid}.md"
        p.write_text(text)
        if exe.is_file() and os.access(exe, os.X_OK):
            try:
                r = subprocess.run([str(exe), "add", str(p)], capture_output=True, text=True, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                return False
            return r.returncode == 0
        import contextlib, io, types

        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                sw.cmd_add(types.SimpleNamespace(file=str(p), id=bid))
            return True
        except SystemExit:
            return False


def _index(root):
    return [c for c in lstate.line_rows(pathlib.Path(root) / "queue-merged" / "INDEX.tsv")[1:] if len(c) >= 2]


def _index_put(root, rows):
    d = pathlib.Path(root) / "queue-merged"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "INDEX.tsv"
    tmp = p.with_name(".INDEX.tsv.tmp")
    tmp.write_text("batch\tmember\tts\tby\n" + "".join("\t".join(r) + "\n" for r in rows))
    tmp.replace(p)


def _index_add(root, batch, members, by):
    _index_put(root, _index(root) + [[batch, m, history.ts_stamp(), by] for m in members])


def _dup_add(merged_dir, winner, member):
    """Record which brief carries a duplicate's work, for `after:`; kept out of INDEX.tsv, whose rows unmerge() restores."""
    with open(merged_dir / "DUPS.tsv", "a") as fh:
        fh.write(f"{winner}\t{member}\t{history.ts_stamp()}\n")


def _restore(root, moved, merged_dir):
    for stem in moved:
        src, dst = merged_dir / f"{stem}.md", root / "queue" / f"{stem}.md"
        if src.exists() and not dst.exists():
            try:
                src.rename(dst)
            except OSError:
                pass


def _group_key(h, body, stem, pri):
    """Only briefs with the same key merge. With no explicit owner the id prefix names it (not for generated kinds like hunt- or rv-)."""
    by = (h.get("by", "").lower(), history.owner_part((m := history.SOURCE_RE.search(body[:500])) and m[1] or ""))
    owner = "" if any(by) or not _is_owner(stem) else history.brief_owner(stem, body)
    return (h.get("cwd", ""), h.get("lane", "any"), *by, owner, pri, h.get("tier", ""), h.get("review", ""), h.get("parallel", ""))


def _fold_text(items, rm):
    """One brief holding every member whole: ids named, shared paragraphs once, the rest verbatim; None if it cannot carry all."""
    parsed = [(p.stem, p, *_cbrief.parse_headers(text)) for p, text in items]
    prios = [_prio(p, rm) for _, p, _, _ in parsed]
    if any(set(h) - CARRY for _, _, h, _ in parsed) or len({_group_key(h, b, s, n) for (s, _, h, b), n in zip(parsed, prios)}) != 1:
        return None
    h0 = parsed[0][2]
    paras = [[x.strip("\n") for x in re.split(r"\n[ \t]*\n", b) if x.strip()] for *_, b in parsed]
    shared = [x for x in paras[0] if all(x in ps for ps in paras[1:])]
    paths = [h.get("paths", "") for _, _, h, _ in parsed]
    head = f"cwd: {h0.get('cwd', '')}\nlane: {settings.effective_lane(h0.get('lane', 'any'))}\n"
    head += f"by: {h0.get('by') or 'consolidate:' + _owner_value([history.brief_owner(s, b) for s, _, _, b in parsed])}\npri: {prios[0]}\n"
    head += "".join(f"{k}: {h0[k]}\n" for k in ("tier", "review", "parallel") if h0.get(k))
    if any(paths):
        head += f"paths: {' '.join(dict.fromkeys(x for v in paths for x in re.split(r'[,\s]+', v) if x))}\n"
    out = [
        f"Members: {', '.join(s for s, *_ in parsed)}. Do each section in order: its own commit and REPORT line, prefixed by its id. A stop or no-change ends that section only; its paths are in its title."
    ]
    if shared:
        out.append("# Applies to every section\n" + "\n\n".join(shared))
    for (stem, _, h, _), ps, pri in zip(parsed, paras, prios):
        out.append(f"## {stem} (pri {pri}" + (f"; paths: {h['paths']}" if h.get("paths") else "") + ")\n" + "\n\n".join(x for x in ps if x not in shared))
    return head + "\n\n".join(out) + "\n"


def _fold(root, merged_dir, bid, paths, sw, rm, dry, cap=12000):
    """Merge queued briefs into bid. Returns the member ids, or [] with every original still queued."""

    def text_of(ps):
        t = _fold_text([(p, p.read_text(errors="replace")) for p in ps], rm)
        return t if t and (cap <= 0 or len(t.encode()) <= cap) else None

    if not text_of(paths):
        return []
    if dry:
        return [p.stem for p in paths]
    moved, ok = [], False
    try:
        for p in paths:
            try:
                p.rename(merged_dir / p.name)
                moved.append(merged_dir / p.name)
            except OSError:
                pass
        ids = [p.stem for p in moved]
        if len(ids) >= 2 and (body := text_of(moved)) and _publish(root, merged_dir, bid, body, ids, sw):
            ok = True
            return ids
        return []
    except OSError:
        return []
    finally:
        if not ok:
            _restore(root, [p.stem for p in moved], merged_dir)


def _publish(root, merged_dir, bid, text, ids, sw):
    """Queue a batch of already moved briefs and index it; on failure the originals go back, unless a runner has the batch."""
    try:
        _add(root, bid, text, sw)
    except Exception as exc: logging.getLogger(__name__).debug("batch publish add failed: %s", type(exc).__name__)
    if any((root / d / f"{bid}.md").exists() for d in ("queue", "taken", "done")):
        try:
            _index_add(root, bid, ids, "groom")
            return True
        except OSError:
            try:
                (root / "queue" / f"{bid}.md").unlink()
            except OSError:
                return True
    _restore(root, ids, merged_dir)
    return False


def _rewrite(p, text):
    """Replace a queued brief; False (nothing written) when a runner took it first."""
    tmp, hold = p.with_name("." + p.name + ".tmp"), p.with_name("." + p.name + ".hold")
    tmp.write_text(text)
    try:
        p.rename(hold)
    except OSError:
        tmp.unlink(missing_ok=True)
        return False
    try:
        tmp.rename(p)
    except OSError:
        hold.rename(p)
        return False
    hold.unlink(missing_ok=True)
    return True


def _overlap_parts(items, sw):
    return overlap_parts(items, lambda it: sw._files_named(it[1]))


def _small_chunks(items, sw):
    units = [c[i : i + 3] for c in _overlap_parts(items, sw) for i in range(0, len(c), 3)]
    out = []
    for u in units:
        dst = next((c for c in out if len(c) + len(u) <= 3), None)
        if dst is None:
            out.append(list(u))
        else:
            dst.extend(u)
    return [c for c in out if len(c) >= 2]


def _merged_text(cwd, items, rm):
    owners = sorted(set(_owner_full(p.stem, text, _b) for p, text, _h, _b in items))

    def item_prio(p, h):
        raw = h.get("pri", h.get("priority"))
        if raw is not None and re.fullmatch(r"[+-]?\d+", raw.strip()):
            return int(raw)
        try:
            return int(rm.priority_of(p))
        except Exception:
            return 5

    pri = max(item_prio(p, h) for p, _text, h, _b in items)
    tier = next((h["tier"] for _p, _text, h, _b in items if h.get("tier")), "")
    review = next((h["review"] for _p, _text, h, _b in items if h.get("review")), "")
    paths = sorted({x for _p, _text, h, _b in items for x in re.split(r"[,\s]+", h.get("paths", "").strip()) if x})
    lanes = {h.get("lane", "any") for _p, _text, h, _b in items}
    pinned = sorted(x for x in lanes if x != "any")
    models = [h.get("model") for _p, _text, h, _b in items if h.get("model")]
    hdr = f"cwd: {cwd}\nlane: {settings.effective_lane(pinned[0]) if len(pinned) == 1 else 'any'}\n" + (f"model: {models[0]}\n" if len(set(models)) == 1 and models else "")
    hdr += (f"tier: {tier}\n" if tier else "") + (f"review: {review}\n" if review else "")
    hdr += f"pri: {pri}\nby: groom:{_owner_value(owners)}\n" + (f"paths: {' '.join(paths)}\n" if paths else "")
    sections = "\n".join(f"\n## {i}. {p.stem}\n{body.strip()}\n" for i, (p, _text, _h, body) in enumerate(items, 1))
    return (
        hdr + f"Do these {len(items)} briefs in order. Each section is independent: its own commit and one final REPORT line prefixed by its brief id. "
        "Keep every section's requested test and report; do not substitute one section's work for another.\n" + sections
    )


def unmerge(root, bid, dry=False):
    """Undo a groom batch/fill merge using queue-merged/INDEX.tsv; refuses once the batch is taken."""
    root = pathlib.Path(root)
    bid = bid[:-3] if bid.endswith(".md") else bid
    if (root / "taken" / f"{bid}.md").exists():
        return f"refused: {bid} is taken; unmerge only while queued"
    if (root / "done" / f"{bid}.md").exists():
        return f"refused: {bid} is already done"
    members = [r[1] for r in _index(root) if r[0] == bid]
    if not members:
        return f"no merged members for {bid} in queue-merged/INDEX.tsv"
    qbatch, merged_dir, q = root / "queue" / f"{bid}.md", root / "queue-merged", root / "queue"
    if not qbatch.exists():
        return f"refused: {bid} is not queued"
    if missing := [m for m in members if not (merged_dir / f"{m}.md").exists()]:
        return f"refused: merged brief(s) missing from queue-merged/: {', '.join(missing)}"
    if clash := [m for m in members if any((root / d / f"{m}.md").exists() for d in ("queue", "taken", "done"))]:
        return f"refused: member(s) already present: {', '.join(clash)}"
    if dry:
        return f"dry: would unmerge {bid} into {len(members)} brief(s): {', '.join(members)}"
    dest = merged_dir / f"{bid}.md"
    if dest.exists():
        dest = merged_dir / f"{bid}.unmerged-{int(time.time())}.md"
    try:
        qbatch.rename(dest)
    except OSError as e:
        return f"refused: move failed: {e}"
    moved = []
    try:
        for m in members:
            (merged_dir / f"{m}.md").rename(q / f"{m}.md")
            moved.append(m)
    except OSError as e:
        stuck = []
        for m in moved:
            try:
                (q / f"{m}.md").rename(merged_dir / f"{m}.md")
            except OSError:
                stuck.append(m)
        if stuck:
            return f"refused: move failed: {e}; left {', '.join(stuck)} released, batch kept at {dest}"
        dest.rename(qbatch)
        return f"refused: move failed: {e}"
    _index_put(root, [r for r in _index(root) if r[0] != bid])
    return f"unmerged {bid} -> {len(members)} brief(s): {', '.join(members)}"
