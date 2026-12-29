"""core.history STATUS.tsv classification, window rows, counts and summary helpers.

Run: python3 -m pytest tests/test_history_status.py -q
"""
import ast
import json
import pathlib
import subprocess
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _p in (str(SRC), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import settings
from swarm.core import history as H  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_rows_cache():
    H._CACHE.clear(); H._FOLDS.clear()
    yield
    H._CACHE.clear(); H._FOLDS.clear()


def _no_systemctl(monkeypatch):
    def boom(*a, **k):
        raise OSError("no systemctl in tests")
    monkeypatch.setattr(H.subprocess, "run", boom)


# ------------------------------------------------------ classification ----

@pytest.mark.parametrize("state,want", [
    ("ok", "ok"), ("reviewed", "ok"), ("fail", "fail"), ("fail rc=1", "fail"),
    ("stopped", "requeue"), ("requeued", "requeue"), ("oom", "requeue"),
    ("fail rc=-15", "requeue"), ("fail rc=-9", "requeue"),
    ("sandbox own-code error: requeued as -retry", "requeue"),
    ("quota", "stop"), ("outage", "stop"), ("rate limited", "stop"),
    ("held", ""), ("skipped", ""),
])
def test_report_outcome(state, want):
    assert H.report_outcome(["t", "free", "job", state]) == want


def test_report_outcome_short_row_is_empty():
    assert H.report_outcome(["t", "free", "job"]) == ""

def test_a_cancelled_stop_is_not_a_requeue():
    assert H.report_outcome(["t", "free", "job", "stopped", "cancelled: operator"]) == ""


def test_report_outcome_accepts_row_dataclass():
    assert H.report_outcome(H.Row(status="ok", cells=["t", "free", "job", "ok"])) == "ok"
    assert H.report_outcome(H.Row(status="stopped", cells=["t", "free", "job", "stopped"])) == "requeue"


def test_counts_classifies_per_lane_and_skips_host_rows():
    rows = [["t", "free", "j1", "ok"], ["t", "free", "j2", "fail"],
            ["t", "free", "j3", "stopped"], ["t", "free", "j4", "quota"],
            ["t", "other", "j5", "ok"], ["t", "free", "-", "ok"], ["t", "free", "j6"]]
    assert H.counts(rows, "free") == {"ok": 1, "stop": 1, "requeue": 1, "fail": 1}


def test_running_counts_taken_by_latest_row_lane():
    rows = [["t", "free", "a", "start"], ["t", "dev", "b", "start"]]
    assert H.running(rows, {"a", "b", "missing"}) == {"free": 1, "dev": 1}
    assert H.running(rows, {"a"}) == {"free": 1}


def test_restart_ages_reads_age_from_stopped_detail():
    rows = [["t", "free", "j1", "stopped", "requeued", "saved: commits=1 age=700s"],
            ["t", "free", "j2", "stopped", "requeued", "no age here"],
            ["t", "free", "j3", "ok", "x", "age=5s"]]
    assert H.restart_ages(rows) == [700]


def test_resumed_attempts_counts_cont_starts():
    rows = [["t", "free", "job-cont", "start"], ["t", "free", "job", "start"],
            ["t", "free", "job2-cont", "ok"], ["t", "free", "job-cont", "stopped"]]
    assert H.resumed_attempts(rows) == 1


# ------------------------------------------------------- attribution ----

def test_by_value_and_owner_part():
    assert H.by_value("cwd: /x\nlane: any\nby: rebase:alice\n") == "rebase:alice"
    assert H.by_value("no header here") == ""
    assert H.owner_part("rebase:alice") == "alice"
    assert H.owner_part("alice") == "alice"


def test_brief_owner_precedence_and_inheritance():
    text = "cwd: /x\nlane: any\nsource: desk-a\n"
    assert H.brief_owner("sw-1", text) == "desk-a"
    by = "cwd: /x\nlane: any\nby: rebase:alice\nsource: desk-a\n"
    assert H.brief_owner("sw-1", by) == "alice"
    assert H.brief_owner("sw-1", "cwd: /x\nlane: any\n") == "sw"
    assert H.brief_owner("", "") == "unknown"


def test_with_by_inserts_and_replaces_after_lane():
    text = "cwd: /x\nlane: any\npriority: 3\nDo it.\n"
    out = H.with_by(text, "run:alice")
    assert out.startswith("cwd: /x\nlane: any\nby: run:alice\npriority: 3\n")
    assert H.with_by(out, "run:bob").startswith("cwd: /x\nlane: any\nby: run:bob\npriority: 3\n")
    assert H.with_by("not a brief\n", "x") == "not a brief\n"


def test_with_by_honours_injected_option_re():
    text = "cwd: /x\nlane: any\npriority: 3\nDo it.\n"
    rx = H.option_re(["priority"])
    assert H.with_by(text, "run:alice", option_re=rx).startswith(
        "cwd: /x\nlane: any\nby: run:alice\npriority: 3\n")


def test_option_re_default_covers_routing_keys():
    rx = H.option_re()
    for key in ("priority", "tier", "where", "model", "review", "worktree"):
        assert rx.match(f"{key}:"), key


# ----------------------------------------------------- windowing/rows ----

def test_status_file_path(tmp_path):
    assert H.status_file(tmp_path) == pathlib.Path(tmp_path) / "STATUS.tsv"


def test_status_rows_windows_by_hours(tmp_path, monkeypatch):
    now = 1_800_000_000.0

    def iso(ago):
        import time
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago))

    (tmp_path / "STATUS.tsv").write_text(
        f"{iso(600)}\tfree\trecent\tok\n"
        f"{iso(3 * 3600)}\tfree\told\tok\n")
    _no_systemctl(monkeypatch)
    assert [r[2] for r in H.status_rows(tmp_path, hours=2, at=now)] == ["recent"]


def test_status_rows_reads_trailing_and_leading_stamps_the_same(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    clock = time.strftime("%H:%MZ", time.gmtime(now - 60))
    (tmp_path / "STATUS.tsv").write_text(
        f"{iso}\tfree\tleading\tok\tdetail\n"
        f"{clock}\tfree\ttrailing\tok\tdetail\t{iso}\n")
    _no_systemctl(monkeypatch)
    rows = {r[2]: r for r in H.status_rows(tmp_path, hours=2, at=now)}
    assert rows["leading"][1:4] == ["free", "leading", "ok"]
    assert rows["trailing"][1:4] == ["free", "trailing", "ok"]


def test_status_rows_keeps_undated_row_only_in_long_window(tmp_path, monkeypatch):
    (tmp_path / "STATUS.tsv").write_text("00:01Z\tfree\tundated\tok\n")
    _no_systemctl(monkeypatch)
    now = 1_800_000_000.0
    assert [r[2] for r in H.status_rows(tmp_path, hours=2, at=now)] == []
    assert [r[2] for r in H.status_rows(tmp_path, hours=25, at=now)] == ["undated"]


def test_running_from_taken_dir_uses_status_then_header(tmp_path):
    (tmp_path / "taken").mkdir()
    (tmp_path / "taken" / "j1.md").write_text("cwd: /x\nlane: free\nDo it\n")
    (tmp_path / "taken" / "j2.md").write_text("cwd: /x\nlane: dev\nDo it\n")
    (tmp_path / "taken" / "j3.md").write_text("cwd: /x\nlane: free\nDo it\n")
    H.append(H.status_file(tmp_path), "12:00Z", "j1", "free", "start", "")
    H.append(H.status_file(tmp_path), "12:01Z", "j2", "dev", "start", "")
    H._CACHE.clear()
    assert H._running(tmp_path, {"free", "dev"}) == {"free": 2, "dev": 1}


# -------------------------------------------------------- summary ----

def test_snapshot_uses_injected_hooks(tmp_path, monkeypatch):
    (tmp_path / "queue").mkdir()
    (tmp_path / "queue" / "q1.md").write_text("cwd: /x\nlane: free\nDo it\n")
    (tmp_path / "taken").mkdir()
    _no_systemctl(monkeypatch)

    def git_text(repo, *args, **kw):
        if args[:2] == ("rev-parse", "--short"):
            return "abc123"
        if args[:2] == ("status", "--porcelain"):
            return " M x.py"
        if args[:3] == ("log", "--merges", "--oneline"):
            return "m1\nm2"
        return ""

    conf = {"lanes": {"free": {"cap": 2}}}
    snap = H.snapshot(tmp_path, conf=conf, now=1_800_000_000.0, hours=2,
                      routing_load=lambda: conf,
                      ready_rows=lambda r: [["repo", "branch", "x", "v1", "v2", "READY"]],
                      train_line=lambda r, n: f"train({n})",
                      git_text=git_text, notify_load=lambda p, d: {})
    assert snap["queue"]["total"] == 1 and snap["queue"]["by_lane"] == {"free": 1}
    assert snap["lanes"]["free"]["cap"] == 2
    assert snap["ready_count"] == 1 and snap["ready"][0]["branch"] == "branch"
    assert snap["ready"][0]["verdict"] == "v1|v2"
    assert snap["train"] == "train(1)"
    assert snap["git"] == {"head": "abc123", "dirty": 1, "merges": ["m1", "m2"]}


def test_snapshot_falls_back_when_no_routing_load(tmp_path, monkeypatch):
    _no_systemctl(monkeypatch)
    monkeypatch.setattr(H, "HOOKS", {})   # loading the `swarm` script elsewhere in the session wires the real routing
    snap = H.snapshot(tmp_path, conf=None, now=1_800_000_000.0)
    assert snap["lanes"] == {} and snap["queue"]["total"] == 0


def test_failure_causes_line(tmp_path):
    (tmp_path / "ops_state.json").write_text(json.dumps(
        {"fixf": {"alpha": {"state": "fixed"}, "beta": {"state": "recurred"}}}))
    (tmp_path / "queue").mkdir()
    (tmp_path / "queue" / "fixf-gamma-20261223.md").write_text("")
    assert H.failure_causes_line(tmp_path) == "failure causes: open fixf 1 / fixed 1 / recurred 1"


def test_fmt_bytes():
    assert H._fmt_bytes(0) == "0 B"
    assert H._fmt_bytes(512) == "512 B"
    assert H._fmt_bytes(1024) == "1.0 KB"
    assert H._fmt_bytes(1024 ** 2) == "1.0 MB"
    assert H._fmt_bytes(1024 ** 3) == "1.0 GB"


def test_work_disk_line_with_no_worktrees(tmp_path):
    (tmp_path / "work").mkdir()
    line = H.work_disk_line(tmp_path)
    assert line.startswith("work 0 B (cap 150 GB") and "no worktrees" in line


def test_repo_from_gitfile(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    assert H._repo_from_gitfile(repo) == str(repo)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert H._repo_from_gitfile(plain) is None


def test_brief_cwd_from_taken(tmp_path):
    (tmp_path / "taken").mkdir()
    (tmp_path / "taken" / "j.md").write_text("cwd: /work/x\nlane: free\nDo it\n")
    assert H._brief_cwd(tmp_path, "j") == "/work/x"
    assert H._brief_cwd(tmp_path, "missing") == ""


def test_news_display_groups_three_lines(tmp_path):
    (tmp_path / "SWARM_NEWS.md").write_text("# header\nA\nB\nC\nD\nE\nF\n")
    assert H.news_display(tmp_path, n=2) == "A\nB\nC\n\nD\nE\nF"


def test_requirements_flag_with_injected_hooks(monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "landing.requirements_file", ("REQUIREMENTS.md", ""))

    class R:
        def __init__(self, out="", rc=0):
            self.stdout, self.returncode = out, rc

    def run_git(repo, args, *, timeout=30, run=None, errors="strict"):
        if args[0] == "diff":
            return R(out="src/x.py\n")
        if args[0] == "cat-file":
            return R(rc=0)
        return R()

    assert H.requirements_flag("/repo", "base", "ref", run_git=run_git, not_code=H._NOT_CODE) == H.REQ_FLAG

    def run_git_reqs(repo, args, *, timeout=30, run=None, errors="strict"):
        if args[0] == "diff":
            return R(out="REQUIREMENTS.md\n")
        return R(rc=1)

    assert H.requirements_flag("/repo", "base", "ref", run_git=run_git_reqs, not_code=H._NOT_CODE) == ""

    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    assert H.requirements_flag(".", "a", "b", run=hang) == ""   # a slow git never stops a review from being queued


REQ_LINE = "If this repo has REQUIREMENTS.md, update it"


@pytest.fixture
def requirements_file(monkeypatch):
    from swarm.core import settings
    monkeypatch.setitem(settings.SETTINGS, "landing.requirements_file", ("REQUIREMENTS.md", ""))


def test_requirements_flag_is_a_note_and_build_brief_updates_doc(requirements_file, tmp_path, monkeypatch):
    from swarm.core import prompt as P
    assert "not a reason to refuse or drop" in H.REQ_FLAG.lower() and "drop until" not in H.REQ_FLAG.lower()
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "REQUIREMENTS.md").write_text("doc\n")
    frames = tmp_path / "frames.json"
    frames.write_text(json.dumps({"enabled": True, "frames": {"build": {"head": "H", "tail": "T"}}}))
    monkeypatch.setattr(P, "PATH", frames)
    brief = f"cwd: {repo}\nlane: any\nFix feature.\n"
    out, _ = P.wrap("t-1", brief, "build", "free")
    assert REQ_LINE in out
    again, _ = P.wrap("t-1", out, "build", "free")
    assert again.count(REQ_LINE) == 1
    assert REQ_LINE not in P.wrap("rv-1", brief, "review", "free")[0]
    empty = tmp_path / "empty"; empty.mkdir()
    assert REQ_LINE not in P.wrap("t-2", f"cwd: {empty}\nlane: any\nFix.\n", "build", "free")[0]


def test_requirements_note_reaches_a_body_only_brief(requirements_file, tmp_path):
    from swarm.core import prompt as P
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "REQUIREMENTS.md").write_text("doc\n")
    body = "lane: any\nFix feature.\n"   # header-stripped body, as claim.py passes it: no cwd: line
    assert REQ_LINE not in P.wrap("t-3", body, "build", "free")[0]
    out, _ = P.wrap("t-3", body, "build", "free", cwd=str(repo))
    assert REQ_LINE in out
    assert REQ_LINE not in P.wrap("rv-3", body, "review", "free", cwd=str(repo))[0]
    empty = tmp_path / "empty"; empty.mkdir()
    assert REQ_LINE not in P.wrap("t-4", body, "build", "free", cwd=str(empty))[0]


def test_current_session_env_and_validation(monkeypatch):
    monkeypatch.setenv("CRSS_SESSION", "my-session")
    assert H.current_session() == "my-session"
    monkeypatch.setenv("CRSS_SESSION", "bad name!")
    assert H.current_session() == ""


def test_current_session_tmux_via_injected_run(monkeypatch):
    monkeypatch.delenv("CRSS_SESSION", raising=False)
    monkeypatch.setenv("TMUX", "1")

    class R:
        returncode = 0
        stdout = "tmux-sess\n"

    assert H.current_session(run=lambda *a, **k: R()) == "tmux-sess"


# ---------------------------------------------------- invariants ----

def test_history_imports_no_flat_root_module():
    tree = ast.parse((SRC / "swarm" / "core" / "history.py").read_text())
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            mods.add(n.module.split(".")[0])
    flat = {"landed_proof", "routing", "swarm_paths", "merge_train",
            "ops_loop", "nudge", "swarm", "pulse"}
    assert not (mods & flat), mods & flat


def test_history_stays_within_budget():
    assert len((SRC / "swarm" / "core" / "history.py").read_text().splitlines()) <= 900


def test_by_header_routes_owner_and_keeps_following_headers():
    import importlib.machinery
    import importlib.util
    from swarm import app  # noqa: F401  (sets the hook)
    from swarm.core.landing import branch
    from swarm.core import notify as recipient

    brief = "cwd: /tmp\nlane: any\nby: merge_train:desk-b\nreview: none\npri: 7\nDo it.\n"
    assert recipient.source_of(brief) == "desk-b"
    assert H.brief_owner("x-1", brief) == "desk-b"
    assert "by" in branch._HEADER_KEYS
    loader = importlib.machinery.SourceFileLoader("sw_by_hdr", str(REPO / "src/swarm/cli.py"))
    sw = importlib.util.module_from_spec(importlib.util.spec_from_loader("sw_by_hdr", loader))
    loader.exec_module(sw)
    h, body = sw.header(brief)
    assert h["by"] == "merge_train:desk-b" and h["review"] == "none" and h["pri"] == "7" and body.startswith("Do it."), (h, body)


def test_status_date_windows_and_ts_helpers(tmp_path):
    import importlib.machinery
    import importlib.util
    import time

    loader = importlib.machinery.SourceFileLoader("swarm_status_date", str(REPO / "src/swarm/cli.py"))
    sw = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_status_date", loader))
    loader.exec_module(sw)
    sw.ROOT = tmp_path
    now = time.time()
    iso = lambda ago: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now - ago))
    old = lambda ago: time.strftime("%H:%MZ", time.gmtime(now - ago))
    (tmp_path / "STATUS.tsv").write_text("\n".join([
        f"{iso(2 * 86400 + 3600)}\tfree\told2d\tok\tx",
        f"{old(86400)}\tfree\toldclock\tyesterday same clock, undated",
        f"{old(600)}\tfree\ttodayclock\tok\tundated same clock today",
        f"{iso(600)}\tfree\tfresh\tok\tx",
        f"{iso(7300)}\tfree\ttwoh\tslightly past 2 h, dated",
        f"{iso(3 * 3600)}\tfree\tthreeh\tok\tx",
    ]) + "\n")
    assert {r[2] for r in sw.status_rows(2)} == {"fresh"}
    assert {r[2] for r in sw.status_rows(24)} == {"fresh", "twoh", "threeh"}
    assert {r[2] for r in sw.status_rows(48)} == {"oldclock", "todayclock", "fresh", "twoh", "threeh"}
    assert H.ts_epoch("2026-12-21T03:21Z") == H.ts_epoch("2026-12-21T03:21:00Z")
    assert H.ts_minute("03:21Z") == 3 * 60 + 21 and H.ts_epoch("03:21Z") is None
    stamp = H.ts_stamp()
    assert len(stamp) == 17 and stamp.endswith("Z") and stamp[10] == "T"


def test_swarm_news_display_caps_at_ten_entries(tmp_path):
    assert H.news_display(tmp_path) == ""
    (tmp_path / "SWARM_NEWS.md").write_text("# head\n\n" + "".join(f"e{i} changed\ndo {i}\nwho {i}\n\n" for i in range(12)))
    out = H.news_display(tmp_path)
    assert out.startswith("e0 changed\ndo 0\nwho 0\n\ne1") and "who 9" in out and "e10" not in out, out

def test_requirements_note_reaches_worktree_cont_and_review_fix_briefs(requirements_file, tmp_path):
    from swarm.core import prompt as P
    from swarm.core.telemetry import brief_type
    repo = tmp_path / "repo"; repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    git("init", "-q", "-b", "main")
    (repo / "REQUIREMENTS.md").write_text("doc\n")
    git("add", "REQUIREMENTS.md"); git("commit", "-qm", "requirements")
    git("checkout", "-q", "-b", "old")
    git("rm", "-q", "REQUIREMENTS.md"); git("commit", "-qm", "drop doc")
    git("checkout", "-q", "main")
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "old"], check=True)
    assert REQ_LINE in P.wrap("t-wt", f"cwd: {wt}\nlane: any\nFix it.\n", "build", "free", cwd=str(wt))[0]
    fix = f"cwd: {repo}\nlane: any\nby: review-fix\nA review said fix first for lane/x-swarm. Fix it.\n"
    assert brief_type("fx-x", fix) == "build"
    assert REQ_LINE in P.wrap("fx-x", fix, brief_type("fx-x", fix), "free")[0]
    orig = f"cwd: {repo}\nlane: any\nFix the parser after the review.\n"
    cont = f"cwd: {repo}\nlane: any\nContinue x: your worktree holds the commits.\nOriginal brief:\n{orig}"
    assert brief_type("x-cont", cont) == "build"
    assert REQ_LINE in P.wrap("x-cont", cont, brief_type("x-cont", cont), "free")[0]


def _hold_lock(path):
    """Child subprocess holding an exclusive flock on path until its stdin closes."""
    import textwrap
    code = textwrap.dedent(f"""\
        import fcntl, sys
        f = open({str(path)!r}, "a")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        print("locked", flush=True)
        sys.stdin.read()
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    """)
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "locked"
    return proc


def _release_lock(proc):
    proc.stdin.close()
    proc.wait(timeout=10)


def test_append_dropped_waits_for_the_dropped_tsv_lock(tmp_path):
    import threading
    (tmp_path / "dropped.tsv").write_text("")
    holder = _hold_lock(tmp_path / "dropped.tsv")
    done = threading.Event()
    t = threading.Thread(target=lambda: (H.append_dropped(tmp_path, ["lane/a-swarm"], "operator: no"), done.set()))
    try:
        t.start()
        assert not done.wait(0.3), "append_dropped wrote while another process held the lock"
    finally:
        _release_lock(holder)
        t.join(timeout=10)
    assert done.is_set()
    assert (tmp_path / "dropped.tsv").read_text() == "lane/a-swarm\toperator: no\t\n"


def test_append_dropped_concurrent_writers_make_intact_rows(tmp_path):
    import textwrap
    code = textwrap.dedent(r"""
        import sys
        sys.path.insert(0, sys.argv[1])
        from swarm.core import history
        root, n = sys.argv[2], int(sys.argv[3])
        for i in range(40):
            history.append_dropped(root, [f"lane/w{n}-{i}-swarm"], f"rejected:tests-fail\tbad\nline {i}")
    """).lstrip("\n")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(SRC), str(tmp_path), str(n)]) for n in range(4)]
    for p in procs:
        assert p.wait(timeout=30) == 0
    lines = (tmp_path / "dropped.tsv").read_text().splitlines()
    assert len(lines) == 160
    for line in lines:
        cells = line.split("\t")
        assert len(cells) == 3, line
        assert "\n" not in line and "\r" not in line
        assert cells[0].startswith("lane/w") and cells[1].startswith("rejected:tests-fail bad line "), line


def test_append_dropped_sanitizes_tabs_and_newlines(tmp_path):
    H.append_dropped(tmp_path, ["lane/a\t-swarm"], "operator: no\nsplit\there", "succ\tx")
    lines = (tmp_path / "dropped.tsv").read_text().splitlines()
    assert len(lines) == 1
    assert len(lines[0].split("\t")) == 3
