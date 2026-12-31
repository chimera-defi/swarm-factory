"""Shared wiring for the swarm command: hooks that core, landing, the box and add-on modules call but may not import.
The cli module passes its globals so late lookups (ROOT, nudge, _nudge_ctx, db_path, runner) still follow cli patches."""
import os
import time
import types

from swarm.addons import after, lazy

reports = lazy("reports")
from swarm.app import routing
from swarm.boxes import agent37
from swarm.core import brief as _brief, campaign as _campaign, config as _config, history as _history, notify as recipient
from swarm.core import privacy, settings as _settings, telemetry as _telemetry
from swarm.core.landing import archive as _archive, branch as _branch, proof as lp, ready as _ready, state as _landing_state, train as _train
from swarm.core.landing.state import ready_rows
from swarm.core.requeue import repo_candidates


def _tested_owner_pr(root):
    try:
        st = recipient.notify_load(_landing_state.train_path(root), {})
        if not isinstance(st, dict) or "auto_repos" not in st: return {}
        dropped = _branch._dropped(root)
        landing = (_config.load() or {}).get("landing") or {}
    except BaseException:
        return {}
    local = tuple(os.path.realpath(os.path.expanduser(str(x))) + os.sep for x in (landing.get("local_auto") or []))
    def in_auto(repo):
        p = os.path.realpath(repo)
        return p in st["auto_repos"] or (p.startswith(local) and not recipient.git(p, "remote")[1])
    out = {}
    for branch, v in st.get("branches", {}).items():
        repo = v.get("repo")
        if v.get("state") != "tested" or branch in dropped or not repo or in_auto(repo): continue
        vs = _branch._tested_verdicts(root, branch, v)
        if "land" not in vs and ("drop" in vs or not any(_branch._review_none(root, t) or not _branch._review_header(root, t) for t in _branch._tested_tids(branch, v))): continue
        train = v.get("train") or f"lane/{_branch._tested_tids(branch, v)[0]}-train"
        sha = recipient.branch_sha(branch, {}, {"r": [repo]}, "r") or v.get("src") or ""
        out[branch] = ([os.path.basename(repo), branch, "", "land", "owner PR from " + train, "READY"], sha)
    return out


def wire(api):
    """Set the hooks on the core, landing, box and add-on modules; api is the cli module's globals dict."""
    root = api["ROOT"]
    _brief.PRIVACY_HIT = lambda text: bool(privacy.privacy_scan(text or ""))
    _brief.PRIVACY_SCAN = lambda text: privacy.privacy_scan(text or "")
    _brief.CONF_LOADER = lambda: _config.load()
    _brief.REPO_CANDIDATES = repo_candidates

    after("reports", lambda reports: reports.PULSE.update(ROOT=root, ready_tsv=_landing_state.ready_path("").name, train_json=_landing_state.train_path("").name, routing=routing,
                         routing_source=_config.ROUTING_NAME, sandbox_a37=agent37, telemetry=_telemetry, archive_land=_archive, notify_once=api["_late"]("notify_once")))

    _history.HOOKS.update(routing_load=lambda *a, **k: _config.load(*a, **k), ready_rows=ready_rows, train_line=lambda root, ready: _branch.status_line(root, ready),
                          git_text=recipient.git_text, notify_load=recipient.notify_load)

    _campaign._CAMPAIGN_HOOKS.update(lp=lp, routing=routing, sr=_history, brief=_brief, history=_history, land_ready=_ready, merge_train=_train, ROOT=root)
    _campaign.ROOT, _campaign.KNOWN = root, _config.HEADER_KEYS

    def nudge_held():
        try: return {os.path.basename(x.rstrip("/")) for x in (_config.load().get("landing") or {}).get("hold", [])}
        except BaseException: return set()

    def nudge_send(s, m, key=None, send_now=False, no_bus_mirror=False):
        return recipient.crss_send(api["nudge"].CRSS, recipient.run_notice, s, m, timeout=120, key=key, send_now=send_now, no_bus_mirror=no_bus_mirror)

    def nudge_ctx():
        r = api["nudge"].ROOT
        return recipient.NudgeCtx(
            root=r, crss=api["nudge"].CRSS, now=api["nudge"].NOW,
            rows_fn=lambda: ready_rows(r),
            status_rows_fn=lambda: _history.rows(_history.status_file(r)),
            row_stamp=_history.row_stamp, brief_owner=_history.brief_owner,
            resolve_recipient=recipient.run_notice,
            send_fn=api["_nudge_send"],
            held_fn=api["_nudge_held"], tested_prs_fn=lambda: api["_tested_owner_pr"](r),
            is_automated=recipient.is_automated, seen_file=recipient.seen_file,
            base_of=recipient._base, pending_bases=recipient.pending_bases)

    crss = _settings.session_cli()
    api.update(_tested_owner_pr=_tested_owner_pr, _nudge_held=nudge_held, _nudge_send=nudge_send, _nudge_ctx=nudge_ctx, CRSS=crss)
    nudge = types.SimpleNamespace(
        ROOT=root, CRSS=crss, NOW=time.time, _LIVE=[None], OWNER=recipient.OWNER,
        parked_names=lambda: recipient.parked_names(api["nudge"]._LIVE[0]),
        wake_failures=lambda live, parked, now: recipient.wake_failures(live, parked, now, api["_nudge_ctx"]()),
        main=lambda: recipient.nudge_main(api["_nudge_ctx"]()),
    )
    api["nudge"] = nudge

    recipient.ROOT = root
    recipient.CRSS = crss
    recipient.HOOKS.update(land_ready=_ready, campaign=_campaign, nudge=nudge, history=_history, landed_info=api["_late"]("_landed_info"),
                           note=lambda *cells: api["runner"]().note(*cells), db_path=lambda root: api["db_path"](root))
    return types.SimpleNamespace(CRSS=crss, nudge=nudge, tested_owner_pr=_tested_owner_pr, nudge_held=nudge_held, nudge_send=nudge_send, nudge_ctx=nudge_ctx)
