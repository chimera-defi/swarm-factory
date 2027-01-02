# merged from test_fx_920_sweep_keys.py
"""standing_fill built kind:repo due keys from repos.public/safe/private as written, so an absolute-path entry
(/srv/ws/repo-b) never matched fill.py's basename-based fill id (hunt-repo-b) and was refused as due forever."""
from swarm.core import queue


def test_absolute_repo_paths_yield_the_basename_fill_uses_in_its_due_key():
    R = {"repos": {"public": ["repo-a", "/srv/ws/repo-b/"], "safe": ["/srv/s/repo-c"],
                   "private": ["/srv/repo-d"], "extra_private": ["/x/extra"], "unowned": ["extra"]}}
    assert queue.sweep_repos(R) == ["repo-a", "repo-b", "repo-c", "repo-d"]

# merged from test_fill_safe_1228.py
"""Repos listed only in repos.safe are owned sweep candidates like public ones."""
import os, subprocess, sys
from conftest import lane
from swarm.core import queue as _fillsafe1228_queue

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_fill_sweeps_repos_listed_in_safe(tmp_path, swarm_stack):
    st = swarm_stack({"any": lane()}, repos={"workspace": str(tmp_path) + "/", "public": [], "safe": ["repo"], "private": [], "extra_private": []})
    repo = tmp_path / "repo"
    repo.mkdir()
    for a in (("init", "-q", "-b", "main"), ("config", "user.email", "t@t"), ("config", "user.name", "t")):
        subprocess.run(["git", "-C", str(repo), *a], check=True)
    (repo / "f.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    assert _fillsafe1228_queue.sweep_repos({"repos": {"safe": ["repo"]}}) == ["repo"]
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    p = subprocess.run([sys.executable, os.path.join(REPO, "src/swarm/fill.py"), "r1", "sec"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    q = list((st.root / "queue").glob("sec-repo-*.md"))
    assert q, (p.stdout, p.stderr)

# merged from test_fill_after_lands_scale_1228.py
"""The after-landing fill must stay one pass: a repo main log of hundreds of commits and hundreds of un-landed rows used to rebuild proof.reverted() per commit index (O(n^2) per land) and re-parse every land ts per row."""
import sqlite3
import subprocess as _fillafterlandsscale1_subprocess
import time

from swarm.core import telemetry_ingest as ingest


def _git(cwd, *args):
    return _fillafterlandsscale1_subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_fill_after_lands_stays_fast_over_a_long_main_log(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@localhost")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("base\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    for i in range(400):
        _git(repo, "commit", "--allow-empty", "-m", f"c{i}")
    con = sqlite3.connect(tmp_path / "t.db")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, merge_sha TEXT, ts TEXT, outcome TEXT, reverted_sha TEXT, repaired_brief TEXT, repaired_ts TEXT, asked_again_ts TEXT)")
    con.execute("CREATE TABLE jobs (id TEXT, job TEXT, brief_id TEXT, ask_id TEXT, started TEXT, queued TEXT, ended TEXT)")
    for i in range(300):
        con.execute("INSERT INTO lands VALUES (?,?,?,?,NULL,NULL,NULL,NULL,NULL)",
                    (f"bf-{i}", str(repo / ".git"), base, f"2026-01-{(i % 28) + 1:02d}T00:00Z"))
    con.commit()
    t0 = time.monotonic()
    n = ingest.fill_after_lands(con, root=tmp_path)
    took = time.monotonic() - t0
    con.commit()
    assert n >= 0
    assert took < 10, f"fill_after_lands took {took:.1f}s over 400 commits x 300 lands"

# merged from test_perf_ops_1229_supply.py
"""ops duty CPU cuts keep the same answers."""
import pathlib

from conftest import git, mkrepo


def test_supply_marked_many_matches_marked_and_uses_one_process(tmp_path, monkeypatch):
    from swarm.core import supply as Q
    repo = mkrepo(tmp_path / "repo")
    (repo / "marked.py").write_text("#!/usr/bin/env python\n# Copyright (c) 2026 vendor\nx = 1\n")
    (repo / "late.py").write_text("x = 1\n" * 8 + "copyright (c) vendor\n")
    (repo / "plain.py").write_text("def f(): return 1\n")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "files")
    paths = ["plain.py", "marked.py", "late.py", "gone.py"]

    def gq(r, *a):
        import subprocess
        x = subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True)
        return x.stdout if x.returncode == 0 else None
    env = type("E", (), {"gq": staticmethod(gq)})()
    want = [Q.marked(str(repo), "main", p, env=env) for p in paths]
    assert want == [False, True, False, False]
    calls = []
    real = Q.subprocess.Popen
    def popen(*a, **k):
        calls.append(a[0]); return real(*a, **k)
    monkeypatch.setattr(Q.subprocess, "Popen", popen)
    got = list(Q.marked_many(str(repo), "main", paths))
    assert got == list(zip(paths, want)) and len(calls) == 1


def test_extensionless_shebang_scripts_are_source_not_refused_by_the_src_gate(tmp_path):
    """The src gate refused every extensionless path, so owned repos' shebang scripts (scripts/coland,
    tgvnc-arm, git hooks) never became supply candidates; an extensionless blob whose first line is a
    shebang is source work, one without it (LICENSE, a data file) stays refused."""
    import types
    from swarm.core import supply as Q
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "tool").write_text("#!/usr/bin/env python3\n" + "x" * 3000 + "\n")
    (repo / "LICENSE").write_text("x" * 3000)
    (repo / "data").write_bytes(b"\x00\x01not a shebang" + b"y" * 3000)
    (repo / "plain.py").write_text("def f(): return 1\n" + "z" * 3000)
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "base")

    def gq(r, *a):
        x = subprocess.run(["git", "-C", str(r), *a], capture_output=True)
        return x.stdout.decode("utf-8", "replace") if x.returncode == 0 else None
    env = types.SimpleNamespace(
        ROOT=None, tidy_base=lambda r: "main",
        git=lambda r, *a: _git(r, *a) or "",
        gq=gq, vendored=lambda r, b, ps: set(), marked=lambda r, b, p: False,
        sw=types.SimpleNamespace(covers=lambda n, x: False, _files_named=lambda t: set()),
    )
    mods, room = Q.supply_repo(str(repo), [], {}, [], time.time(), env=env)
    out = list(mods)
    assert "tool" in out, "extensionless shebang script is source work"
    assert "plain.py" in out
    assert "LICENSE" not in out and "data" not in out, "extensionless non-shebang blobs stay refused"


def test_web_source_and_docs_route_code_are_supply_candidates(tmp_path):
    """HTML/CSS are frontend source, and a docs path segment can be application code
    (walletradar frontend/src/app/docs, dispatchbench docs/page): the skip gate is for
    tests, vendored copies, examples and build output, not every source file under docs."""
    import types
    from swarm.core import supply as Q
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    files = {
        "app/index.html": "<main>app</main>\n",
        "assets/site.css": "body { color: black; }\n",
        "frontend/src/app/docs/page.tsx": "export default function Docs() { return null }\n",
        "docs/page/sort.js": "export const sort = xs => xs.sort()\n",
        "docs/notes.md": "# notes\n",
        "examples/demo.js": "console.log('demo')\n",
        "tests/test_app.py": "def test_app(): pass\n",
        "app/data.json": "{}\n",
    }
    for name, text in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + "x" * 3000 + "\n")
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "base")

    def gq(r, *a):
        x = subprocess.run(["git", "-C", str(r), *a], capture_output=True)
        return x.stdout.decode("utf-8", "replace") if x.returncode == 0 else None
    env = types.SimpleNamespace(
        ROOT=None, tidy_base=lambda r: "main",
        git=lambda r, *a: _git(r, *a) or "",
        gq=gq, vendored=lambda r, b, ps: set(), marked=lambda r, b, p: False,
        sw=types.SimpleNamespace(covers=lambda n, x: False, _files_named=lambda t: set()),
    )
    out = list(Q.supply_repo(str(repo), [], {}, [], time.time(), env=env)[0])
    for path in ("app/index.html", "assets/site.css", "frontend/src/app/docs/page.tsx", "docs/page/sort.js"):
        assert path in out, f"{path} is real source work"
    for path in ("docs/notes.md", "examples/demo.js", "tests/test_app.py", "app/data.json"):
        assert path not in out, f"{path} stays refused"
