"""ASKS 920: rows without a runnable check get the repo's test suite instead of running dry."""
from types import SimpleNamespace

from swarm.core import queue, settings


def _repos(tmp_path):
    py = tmp_path / "repo-py"; (py / "tests").mkdir(parents=True); (py / "pyproject.toml").write_text("[tool.pytest]\n")
    (py / "tests" / "test_x.py").write_text("def test_ok(): pass\n")
    js = tmp_path / "repo-js"; js.mkdir(); (js / "package.json").write_text('{"scripts": {"test": "node t.js"}}\n')
    bare = tmp_path / "repo-bare"; bare.mkdir(); (bare / "README.md").write_text("hi\n")
    return py, js, bare


def test_runnable_check_falls_back_to_the_repo_test_suite(tmp_path):
    py, js, bare = _repos(tmp_path)
    assert queue.runnable_check(str(py), "fix parser", "none") == "python3 -m pytest -q"
    assert queue.runnable_check(str(js), "fix ui", "see swarm/OPS_LOOP.log") == "npm test"
    assert queue.runnable_check(str(bare), "tidy docs", "none") == ""
    assert queue.runnable_check(str(py), "fix parser", "pytest test_x.py") == "pytest test_x.py"
    assert queue.runnable_check(str(bare), "run `go test ./...`", "") == "go test ./..."


def test_backfill_queues_rows_that_only_had_no_runnable_check(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setitem(settings.SETTINGS, "refill.enabled", (True, ""))
    py, js, bare = _repos(tmp_path)
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True)
    rows = [(str(i), f"fix item {i} in {py}/src.py", "none", f"- [ ] {i} | d | fix {i} | owner | none | x") for i in range(1, 11)]
    rows += [(str(i), f"fix item {i} in {js}/app.js", "see swarm/OPS_LOOP.log", f"- [ ] {i} | d | fix {i} | owner | none | x") for i in range(11, 16)]
    rows += [(str(i), f"tidy item {i} in {bare}/README.md", "none", f"- [ ] {i} | d | tidy {i} | owner | none | x") for i in range(16, 19)]
    added = []
    env = SimpleNamespace(
        ROOT=root, QUALITY="", DRY=False, DRAFTS=root / "drafts", WS="", LEDGER=root,
        intake=lambda: ([], 0), queued_count=lambda supply=True: 0,
        read=lambda p: "", landed_file=lambda r: r / "landed.txt",
        open_rows=lambda: iter(rows),
        bounded=lambda rid, title, check, line: queue.bounded(rid, title, check, line, env=env),
        seen=lambda base, landed, repo: any(b.startswith(base + "-") for b, _ in added),
        said_done=lambda base: None, row_work_exists=lambda repo, line: True,
        brief_text=lambda repo, rid, title, check: queue.brief_text(repo, rid, title, check, env=env),
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        draft=lambda st, vague, gated=False: "",
        model_loop=lambda st, name, body: body(),
        sw=SimpleNamespace(load=lambda: {"repos": {}}),
        git=lambda *a: "",
        repo_of=lambda text: next((str(p) for p in (py, js, bare) if str(p) in text), None),
    )
    queue.backfill({}, env=env)
    queue.backfill({}, env=env)   # the 8-per-pass cap spreads the 15 rows over two passes
    line = queue.backfill({}, env=env)
    ids = sorted(int(b.split("-")[1]) for b, _ in added)
    assert ids == list(range(1, 16)), line
    assert "skipped 3 no runnable check" in line and "15 already seen" in line, line
    by_id = {int(b.split("-")[1]): t for b, t in added}
    assert "python3 -m pytest -q" in by_id[1] and "npm test" in by_id[11]
