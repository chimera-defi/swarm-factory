"""Landing verbs: land, train, tune, ops, land-ready, landed-verify, deploy and the public mirror."""

def _land_one(root, repo, br, base):
    """Land one branch through the merge train (the one lander), else say in one line why not."""
    repo = str(repo)
    res, waited = "", 0
    limit = float(_settings.get("landing.wait_s") or 600)
    while True:
        with contextlib.redirect_stdout(io.StringIO()):   # the pass's phase lines are diagnostics, not the verdict
            res = _train.run_tick(root=root, only_repo=repo, only_branch=br)
        if "another pass is running" not in res: break
        waited += 1
        time.sleep(5)
        if waited * 5 >= limit: return "merge train still busy; rerun the land command"
    name = pathlib.Path(repo).name
    mine = [p.split(" [briefs")[0] for p in res.split("; ") if p.startswith(f"{name} {br}: ")]
    anc = _branch._g(repo, "merge-base", "--is-ancestor", br, base)[0] == 0
    if anc and mine and ": merged" in mine[0]: return mine[0]
    if anc: return f"{br} already in {base}"
    if mine: return mine[0]
    if "another pass is running" in res: return "merge train busy; rerun the land command"
    if br in _ready.dropped_branches(root): return f"{br} dropped, not landed"
    for c in ready_rows(root):
        if len(c) > 5 and br in (c[0], c[1]):
            return f"{br}: {c[6] or c[5] or 'not ready to land'}"
    return f"{br}: no LAND_READY row (nothing reviewed to land)"


def cmd_land(a):
    as_json = bool(getattr(a, "json", False))
    tid = getattr(a, "id", None)
    if tid:
        lr = _ready; tid = tid.removesuffix(".md"); w = ROOT / "work" / tid
        if not (w / ".git").exists():
            for d in ("taken", "queue", "done"):
                _d, _p, h = brief_header(tid, d)
                if h.get("worktree"): w = ROOT / "work" / h["worktree"]; break
        if not (w / ".git").exists(): _fail(f"land: no worktree work/{tid} to diff", 2)
        br = lr.git(str(w), "rev-parse", "--abbrev-ref", "HEAD")
        if not br: _fail(f"land: worktree {w} is not on a branch", 2)
        common = lr.git(str(w), "rev-parse", "--path-format=absolute", "--git-common-dir")
        repo = str(pathlib.Path(common).parent) if common else ""
        base = lr.base_of(repo) if repo else "HEAD"
        fork = lr.git(str(w), "merge-base", base, br) or base   # the branch's own changes start at its fork point
        diff = lr.git(str(w), "diff", "--stat", f"{fork}..{br}") or "(no changes)"
        if not as_json: print(f"{tid}: {br} vs {base}\n" + diff)
        if getattr(a, "dry", False):
            if as_json: print(json.dumps({"id": tid, "branch": br, "base": base, "state": "dry", "diff": diff}))
            return
        land_line = _land_one(ROOT, repo, br, base) if repo else f"{br}: no repo worktree to land"
        if land_line and not as_json: print(land_line)
    _ready.save_table(ROOT)
    out = ready_path(ROOT).read_text(errors="replace")
    rows = [l for l in out.splitlines() if "\t" in l]
    nready = sum(1 for l in rows if l.endswith("READY") or "\tREADY\t" in l)
    if as_json: print(json.dumps({"state": "ok", "ready": nready, "rows": len(rows), **({"id": tid} if tid else {}), **({"land": land_line} if tid and land_line else {})}))
    else: print(f"LAND_READY: {nready} READY of {len(rows)} branches")


def cmd_train(a):
    """The landing pass (timer duty)."""
    raise SystemExit(subprocess.run(_swarm("ops", "--train", *(["--dry"] if a.dry else []))).returncode)


def cmd_tune(a):
    """The lane cap pass (timer duty)."""
    raise SystemExit(subprocess.run(_swarm("ops", "--tune", *(["--dry"] if a.dry else []))).returncode)


def cmd_ops(a):
    """One maintenance pass (core duties, or only landing or lane caps); its module reads --dry from the command line."""
    _ops().cli([f"--{k}" for k in ("train", "tune", "dry") if getattr(a, k)])()


def cmd_land_ready(a=None):
    if getattr(a, "triage", False):
        from swarm.addons import land_share as _ls
        print("\t".join(_ls.TRIAGE_HEADER))
        for r in _ls.triage_ready(ROOT): print("\t".join(str(r[k]) for k in _ls.TRIAGE_HEADER))
        return
    for r in _ready.rows(_ready.listed_repos(load().get("landing", {}), ROOT)): print("\t".join(r[:7]))


def cmd_sync_public(_):
    raise SystemExit(importlib.import_module("swarm.addons.sync_public").main())


def cmd_landed_verify(a):
    """Audit the landed ledger against landed_proof; dry by default, --apply removes and requeues false rows."""
    root = pathlib.Path(a.root).expanduser().resolve() if getattr(a, "root", None) else ROOT
    print(_archive.render(_archive.scan(root, _telemetry.db_path(root), apply=a.apply)), end="")


def cmd_deploy(a):
    if not getattr(a, "back", False) and not needs.systemd_user_ok(): _fail("deploy: " + needs.SYSTEMD_FIX, 1)
    _release.main(a, config_path=_config.PATH)
