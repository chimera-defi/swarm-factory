from types import SimpleNamespace

from swarm.core import queue, settings


def test_backfill_skips_a_row_with_a_live_or_held_job(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setitem(settings.SETTINGS, "refill.enabled", (True, ""))
    root = tmp_path / "root"
    (root / "queue").mkdir(parents=True)
    (root / "taken").mkdir()
    (root / "taken" / "fx-731-recap-1225.md").write_text("cwd: /w/repo\nlane: any\ntask\n")
    added = []
    rows = [
        ["05:24Z", "prime", "fx-732-recap-1225", "held", "low memory"],
        ["05:49Z", "prime", "fx-730-old-1225", "ok", "commits=1 sha=abc"],
        ["05:50Z", "prime", "fx-733-done-1225", "ok", "commits=1 sha=def"],
    ]
    env = SimpleNamespace(
        ROOT=root, QUALITY="", DRY=False,
        intake=lambda: ([], 0), queued_count=lambda supply=True: 0,
        read=lambda p: "", landed_file=lambda r: r / "landed.txt",
        open_rows=lambda: iter([("731", "t", "pytest test_x.py", "line"),
                                ("732", "t", "pytest test_x.py", "line"),
                                ("733", "t", "pytest test_x.py", "line")]),
        bounded=lambda rid, title, check, line: ("/w/repo", None),
        said_done=lambda base: None, row_work_exists=lambda repo, line: True,
        brief_text=lambda repo, rid, title, check: f"cwd: {repo}\nlane: any\ntask {rid}\n",
        add_brief=lambda bid, text: added.append(bid) or True,
        draft=lambda st, vague, gated=False: "",
        model_loop=lambda st, name, body: body(),
        sw=SimpleNamespace(status_rows=lambda hours: rows),
        git=lambda *a: "",
    )
    env.seen = lambda base, landed, repo: queue.seen(base, landed, repo, env=env)
    line = queue.backfill({}, env=env)
    assert "added bf-733-" in line, line
    assert not any(b.startswith(("bf-731-", "bf-732-")) for b in added), added
    assert [b.split("-")[1] for b in added] == ["733"], added


def test_low_queue_draft_runs_before_step_and_preserves_pending(tmp_path):
    env = SimpleNamespace(ROOT=tmp_path, _queued=[], loop_key=queue.loop_key,
                          loop_due=queue.loop_due, log_line=lambda *args: None,
                          loop_outcome=lambda st, ids, now: ("pending" if ids else None, None))
    st = {"loops": {"model:draft": {"last": 20000, "step": 0}}}
    def body():
        env._queued.append("new")
        return "ran"
    env.queued_count = lambda supply=True: 10
    assert queue.model_loop(st, "draft", body, 20001, env=env) is None
    env.queued_count = lambda supply=True: 9
    assert queue.model_loop(st, "draft", body, 20002, env=env) == "ran"
    assert queue.model_loop(st, "draft", lambda: "again", 20003, env=env) == "again"
    assert st["model_loops"]["draft"]["pending"] == ["new"]


def test_one_scan_covers_all_missing_rows_once(tmp_path):
    jobs = []
    config = {"site": {"owners": {"desk": ["active", "retired"]}}, "repos": {"unowned": ["retired"]}}
    env = SimpleNamespace(DRAFTS=tmp_path, WS=tmp_path, ROOT=tmp_path, DRY=False,
                          sw=SimpleNamespace(load=lambda: config), draft_slot=lambda: "",
                          add_brief=lambda name, text: jobs.append(name) or True)
    rows = [(str(i), f"task {i}", "") for i in range(96)]
    st = {}
    assert "drafting 96" in queue._draft(st, rows, env=env)
    assert not queue._draft(st, rows, env=env)
    assert len(jobs) == 1
    listing = (tmp_path / f"rows-{jobs[0]}.md").read_text()
    assert listing.startswith("Eligible repos: active\n")
    assert listing.count("check:") == 96


def test_row_history_shared_until_status_changes(tmp_path):
    status = tmp_path / "STATUS.tsv"
    status.touch()
    calls = []
    rows = [["now", "lane", "fx-734-job", "held"]]
    env = SimpleNamespace(ROOT=tmp_path, sw=SimpleNamespace(status_rows=lambda h: calls.append(h) or rows))
    queue.ask_step_blocked("734", "line", env=env)
    assert queue.row_busy("bf-734", env=env)
    assert not queue.said_done("bf-734", env=env)
    assert calls == [336]
    rows.append(["now", "lane", "fx-734-job", "ok"])
    status.write_text("changed")
    assert not queue.row_busy("bf-734", env=env)
    assert calls == [336, 336]
