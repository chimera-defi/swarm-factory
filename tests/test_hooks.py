"""Post-job checks, template versions and their stats sections."""
import datetime as dt
import json
import os
import pathlib
import sys
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path: sys.path.insert(0, _p)

from swarm import hooks
from swarm.core import prompt as P


def _hash(prefix, on=True):
    for i in range(5000):
        jid = f"{prefix}{i}"
        if bool(P._hash_arm(jid, 0.5, P.SALT)) == on: return jid
    raise AssertionError("no id for arm")


def _mods():
    return {c["name"]: c for c in hooks.load_checks()}


def test_shipped_checks_found_by_listing():
    names = set(_mods())
    assert {"tests_deleted_weakened", "swallowed_errors", "empty_done"} <= names
    assert all(c["measure"] for c in hooks.load_checks())


def test_added_file_is_a_check_and_a_raising_check_is_an_error(tmp_path):
    (tmp_path / "good.py").write_text("NAME='good'\nMEASURE='m'\nKINDS=('build',)\ndef check(diff, final_text):\n    return 'hit' if diff else None\n")
    (tmp_path / "bad.py").write_text("NAME='bad'\nMEASURE='m'\nKINDS=('build',)\ndef check(diff, final_text):\n    raise RuntimeError('boom')\n")
    mods = hooks.load_checks(tmp_path)
    assert {c["name"] for c in mods} == {"good", "bad"}
    res = hooks.run("b-1", "build", "x", "", checks=mods)
    assert res["good"] == {"status": "flagged", "finding": "hit"}
    assert res["bad"]["status"] == "error" and "boom" in res["bad"]["error"]


def test_tests_deleted_weakened_check():
    c = _mods()["tests_deleted_weakened"]["check"]
    diff = """--- a/tests/test_a.py
+++ b/tests/test_a.py
@@ -1,6 +1,3 @@
-def test_one():
-    assert foo() == 1
+@pytest.mark.skip
 def test_two():
     assert bar() == 2
"""
    got = c(diff, "")
    assert "test_one" in got and "assert" in got and "skip" in got
    assert c("--- a/a.py\n+++ b/a.py\n+def test_new():\n+    assert x\n", "") is None
    for added in (
        '+    if not shutil.which("foo"):\n+        pytest.skip("no foo")',
        '+@pytest.mark.skipif(not os.path.exists("x"), reason="missing")',
        '+pytestmark = pytest.mark.skipif(not shutil.which("foo"), reason="missing")',
        '+@unittest.skipUnless(shutil.which("foo"), "missing")',
        '+    self.skipTest("missing file")',
    ):
        d = "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -1,2 +1,4 @@\n def test_x():\n" + added + "\n     assert x\n"
        out = c(d, "")
        assert out and "skip" in out, (added, out)


def test_oversized_review_diff_check():
    mod = _mods()["oversized_review_diff"]

    def file_diff(path, adds, dels):
        return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,{dels} +1,{adds} @@\n"
                + "".join(f"-old {i}\n" for i in range(dels)) + "".join(f"+new {i}\n" for i in range(adds)))

    over = file_diff("src/x.py", 21, 20) + file_diff("reports/rv-x.md", 100, 100)
    res = hooks.run("rv-x", "review", over, "", checks=[mod])
    assert res["oversized_review_diff"]["status"] == "flagged"
    assert "41" in res["oversized_review_diff"]["finding"] and ">40" in res["oversized_review_diff"]["finding"]
    assert mod["check"](file_diff("src/x.py", 20, 20) + file_diff("reports/rv-x.md", 100, 100), "") is None
    assert "oversized_review_diff" not in hooks.run("b-x", "build", over, "", checks=[mod])
    assert hooks.run("rv-x-retry", "review", over, "", checks=[mod])["oversized_review_diff"]["status"] == "flagged"
    assert "oversized_review_diff" not in hooks.run("fx-915-handland2-1226", "review", over, "", checks=[mod])


def test_swallowed_errors_check():
    c = _mods()["swallowed_errors"]["check"]
    bare = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,3 @@\n try:\n+    except Exception:\n+        pass\n"
    assert "pass" in c(bare, "")
    wide = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n try:\n-    except (ValueError, KeyError):\n+    except Exception:\n"
    assert "widened" in c(wide, "")
    assert c("--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n try:\n+    except ValueError:\n+        return None\n", "") is None


def test_empty_done_check_and_maintenance_skip():
    c = _mods()["empty_done"]["check"]
    assert c("", "All done. Tests pass.") == "claims done with no diff"
    assert c("", "Not done: blocked on missing key.") is None
    assert c("+x\n", "All done.") is None
    res = hooks.run("res-abc-123", "build", "", "All done.")
    assert "empty_done" not in res


def test_frame_version_ab_split_and_salted_arm():
    on, off = _hash("x-", True), _hash("x-", False)
    frame = {"build": {"name": "build-frame", "version": 1, "head": "BASE-H", "tail": "BASE-T",
                       "next": {"head": "NEXT-H", "tail": "NEXT-T", "version": 2, "share": 0.5}}}
    saved = P.conf
    P.conf = lambda: {"enabled": True, "ab": None, "off_lanes": [], "frames": frame, "templates": {}}
    try:
        text_on, name_on = P.wrap(on, "Fix it.", "build", "free")
        text_off, name_off = P.wrap(off, "Fix it.", "build", "free")
    finally:
        P.conf = saved
    assert name_on == "build-frame@2" and "NEXT-H" in text_on and "NEXT-T" in text_on
    assert name_off == "build-frame@1" and "BASE-H" in text_off and "BASE-T" in text_off
    assert P._hash_arm(on + "-cont", 0.5, P.SALT) == P._hash_arm(on, 0.5, P.SALT)


def test_the_shipped_frames_run_no_trial():
    raw = json.loads((REPO / "src/swarm/core/frames.json").read_text())
    for k in ("build", "build-good", "rv", "scan", "plan"):
        assert "next" not in raw[k]
    assert not any("next" in t or t.get("lanes") for t in raw["templates"].values())
    assert raw["ab"] is None and not raw["off_lanes"] and not raw["build_good"] and not raw["context_pack"]
    assert raw["build"]["head"].startswith("Do the work directly")
    assert raw["build"]["tail"] == "Run the named check once and state the verdict in under 20 lines."


def test_candidate_templates_reach_only_the_jobs_their_gates_pick():
    slot = lambda name, kind, **kw: {"name": name, "version": 1, "kinds": [kind], "lanes": ["fireworks", "vercel"], **kw}
    with_next = {"templates": {
        "job_tail": slot("job_tail", "build"),
        "RV_ASK": slot("RV_ASK", "review", requires="Read the diff and run the tests it touches. Fix real defects only"),
        "rebuild_move": slot("rebuild_move", "build", ids=["pair-"], next={
            "tail": "A move keeps behaviour line for line: keep docstrings, and keep one statement per line.",
            "version": 2, "share": 0.5, "append": True})}}
    with_next["templates"]["job_tail"]["next"] = {"tail": "Keep every test the brief does not name, and keep it passing; a failing test is a finding: fix the code or report it.", "version": 2, "share": 0.5, "append": True}
    with_next["templates"]["RV_ASK"]["next"] = {"tail": "A removed or weakened test of behaviour the code still has is a defect, and so is a cut or move that drops behaviour callers use.", "version": 2, "share": 0.5, "append": True}
    on, off = _hash("pair-", True), _hash("pair-", False)
    saved = P.conf
    P.conf = lambda: {"enabled": True, "ab": None, "off_lanes": [], "frames": {}, "templates": with_next["templates"]}
    try:
        t_on, a_on = P.template(on, "job_tail", "BASE TAIL", lane="fireworks", kind="build")
        t_off, a_off = P.template(off, "job_tail", "BASE TAIL", lane="fireworks", kind="build")
        assert a_on == "job_tail@2" and "Keep every test the brief does not name" in t_on
        assert a_off == "job_tail@1" and t_off == "BASE TAIL"
        assert P.template(on, "job_tail", "BASE TAIL", lane="godeepseek", kind="build") == ("BASE TAIL", None)
        rv = "Independent review. Read the diff and run the tests it touches. Fix real defects only (wrong logic). End."
        r_on, ra = P.template(on, "RV_ASK", rv, lane="vercel", kind="review")
        assert ra == "RV_ASK@2" and "A removed or weakened test of behaviour" in r_on
        assert P.template(on, "RV_ASK", "no ask here", lane="vercel", kind="review") == ("no ask here", None)
        m_on, ma = P.template(on, "rebuild_move", "Move it.", lane="fireworks", kind="build")
        assert ma == "rebuild_move@2" and "A move keeps behaviour line for line" in m_on
        assert "keep docstrings" in m_on and "one statement per line" in m_on
        assert P.template(on, "rebuild_move", "Move it.", lane="fireworks", kind="build")
        assert P.template("other-x", "rebuild_move", "Move it.", lane="fireworks", kind="build")[1] is None
    finally:
        P.conf = saved


def test_stats_sections_per_check_and_template_version(tmp_path, monkeypatch, capsys):
    from swarm.core import telemetry as T
    from swarm.addons import views, scorecard
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", routing)
    out = tmp_path / "out"; out.mkdir()
    con = T.connect()
    now = dt.datetime.now(dt.timezone.utc)
    iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    for rid, job, landed, fresh in (("r1", "a-1", 1, 150), ("r2", "a-2", 0, 30)):
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed,tok_in_fresh,tok_output) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (rid, job, "fireworks", "work", "build", iso, iso, iso, 1, 1, landed, fresh, 0))
    con.commit(); con.close()
    (out / "a-1.json").write_text(json.dumps({
        "task": "a-1", "lane": "fireworks", "end": iso, "frame": "build-frame@2", "templates": {"job_tail": "job_tail@2"},
        "hooks": {"tests_deleted_weakened": {"status": "flagged", "finding": "x"}, "swallowed_errors": {"status": "clean"},
                  "empty_done": {"status": "clean"}}}))
    (out / "a-2.json").write_text(json.dumps({
        "task": "a-2", "lane": "fireworks", "end": iso, "frame": "build-frame@2", "templates": {"job_tail": "job_tail@1"},
        "hooks": {"tests_deleted_weakened": {"status": "clean"}, "swallowed_errors": {"status": "clean"},
                  "empty_done": {"status": "flagged", "finding": "claims done with no diff"}}}))
    checks, templates = views.hooks_stats(T, "24h", None)
    by_check = {c["name"]: c for c in checks}
    tdel = by_check["tests_deleted_weakened"]
    assert tdel["jobs"] == 2 and tdel["flagged_share"] == 0.5 and tdel["landed_share"] == 0.5
    assert tdel["fresh_tokens_per_landed_job"] == 150 and tdel["fix_or_revert_24h"] is None
    assert by_check["swallowed_errors"]["flagged_share"] == 0.0
    by_arm = {t["name"]: t for t in templates}
    assert by_arm["build-frame@2"]["jobs"] == 2 and by_arm["build-frame@2"]["flagged_share"] == 1.0
    assert by_arm["job_tail@2"]["jobs"] == 1 and by_arm["job_tail@1"]["jobs"] == 1
    views.stats_view(T, scorecard.SUMCOLS, "24h", None, None)
    got = json.loads(capsys.readouterr().out)
    assert {c["name"] for c in got["checks"]} >= {"tests_deleted_weakened", "swallowed_errors", "empty_done"}
    assert any(t["name"] == "job_tail@2" for t in got["templates"])


def test_stats_check_flag_counts_and_since(tmp_path, monkeypatch, capsys):
    from swarm.core import telemetry as T
    from swarm.addons import views, scorecard
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", routing)
    out = tmp_path / "out"; out.mkdir()
    con = T.connect()
    now = dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh = (now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for rid, job, ended, status in (("r1", "a-old", old, "flagged"), ("r2", "a-new", fresh, "flagged"), ("r3", "a-clean", fresh, "clean")):
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (rid, job, "fireworks", "work", "build", ended, ended, ended, 1, 1, 0))
        (out / f"{job}.json").write_text(json.dumps({"task": job, "lane": "fireworks", "end": ended,
                                                    "hooks": {"tests_deleted_weakened": {"status": status}}}))
    con.commit(); con.close()
    since = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    checks, _ = views.hooks_stats(T, "24h", None, since=since)
    c = {x["name"]: x for x in checks}["tests_deleted_weakened"]
    assert c["jobs"] == 2 and c["flagged"] == 1 and c["flagged_share"] == 0.5
    checks_all, _ = views.hooks_stats(T, "24h", None)
    assert {x["name"]: x for x in checks_all}["tests_deleted_weakened"]["flagged"] == 2
    views.stats_view(T, scorecard.SUMCOLS, "24h", None, None, since=since)
    got = json.loads(capsys.readouterr().out)
    assert {x["name"]: x for x in got["checks"]}["tests_deleted_weakened"]["flagged"] == 1


def test_template_stats_mature_n_bootstrap_ranges_and_diff(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    from swarm.addons import views
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", routing)
    out = tmp_path / "out"; out.mkdir()
    con = T.connect()
    now = dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    young = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    jobs = [("1a", "job_tail@1", old, 1, 100), ("1b", "job_tail@1", old, 0, 200),
            ("1c", "job_tail@1", old, 1, 300), ("1d", "job_tail@1", old, 0, 400),
            ("1e", "job_tail@1", young, 0, 999),
            ("2a", "job_tail@2", old, 1, 50), ("2b", "job_tail@2", old, 1, 150),
            ("2c", "job_tail@2", old, 1, 250), ("2d", "job_tail@2", old, 0, 350),
            ("2e", "job_tail@2", young, 1, 1000)]
    for jid, arm, end, landed, fresh in jobs:
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed,tok_in_fresh,tok_output) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", ("r" + jid, jid, "fireworks", "work", "build", end, end, end, 1, 1, landed, fresh, 0))
        (out / f"{jid}.json").write_text(json.dumps({"task": jid, "lane": "fireworks", "end": end, "templates": {"job_tail": arm}}))
    con.commit(); con.close()
    _, templates = views.hooks_stats(T, "24h", None)
    by_arm = {t["name"]: t for t in templates}
    a1, a2 = by_arm["job_tail@1"], by_arm["job_tail@2"]
    assert a1["jobs"] == 5 and a1["landed_share"] == 0.4 and a1["fresh_tokens_per_landed_job"] == 200
    assert a1["mature_jobs"] == 4 and a1["mature_landed_share"] == 0.5
    assert a2["jobs"] == 5 and a2["landed_share"] == 0.8 and a2["fresh_tokens_per_landed_job"] == 362
    assert a2["mature_jobs"] == 4 and a2["mature_landed_share"] == 0.75
    for arm in (a1, a2):
        lo, hi = arm["landed_share_ci95"]
        assert 0 <= lo <= arm["mature_landed_share"] <= hi <= 1
        lo, hi = arm["fresh_tokens_per_landed_job_ci95"]
        assert lo <= arm["fresh_tokens_per_landed_job"] <= hi
    d = a2["diff_vs_1"]
    assert d["landed_share"] == 0.25
    lo, hi = d["landed_share_ci95"]
    assert -1 <= lo <= d["landed_share"] <= hi <= 1 and (lo, hi) != (0.25, 0.25)


def test_template_stats_merged_jobs_and_unnamed_test_deletions(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    from swarm.addons import views
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", routing)
    out = tmp_path / "out"; out.mkdir()
    con = T.connect()
    now = dt.datetime.now(dt.timezone.utc)
    iso = (now - dt.timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    jobs = [("m1", 1, "job_tail@1", "removed test function(s): test_a, test_b"),
            ("m2", 1, "job_tail@1", "removed test function(s): test_c"),
            ("m3", 0, "job_tail@1", "removed test function(s): test_ignored"),
            ("m4", 1, "job_tail@2", "")]
    for jid, landed, arm, finding in jobs:
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed,tok_in_fresh,tok_output) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", ("r" + jid, jid, "fireworks", "work", "build", iso, iso, iso, 1, 1, landed, 100, 0))
        hooks = {"tests_deleted_weakened": {"status": "flagged" if finding else "clean", "finding": finding}, "swallowed_errors": {"status": "clean"}}
        (out / f"{jid}.json").write_text(json.dumps({"task": jid, "lane": "fireworks", "end": iso, "templates": {"job_tail": arm}, "hooks": hooks}))
    con.commit(); con.close()
    checks, templates = views.hooks_stats(T, "24h", None)
    by_check = {c["name"]: c for c in checks}
    tdel = by_check["tests_deleted_weakened"]
    assert tdel["merged_jobs"] == 3 and tdel["unnamed_test_deletions_per_merge"] == 1.0
    by_arm = {t["name"]: t for t in templates}
    a1, a2 = by_arm["job_tail@1"], by_arm["job_tail@2"]
    assert a1["merged_jobs"] == 2 and a1["unnamed_test_deletions_per_merge"] == 1.5
    assert a2["merged_jobs"] == 1 and a2["unnamed_test_deletions_per_merge"] == 0.0
    assert a1["mature_jobs"] == 3 and a1["mature_landed_share"] == round(2 / 3, 3)
    assert "landed_share_ci95" in a1 and "fresh_tokens_per_landed_job_ci95" in a1


def test_stats_unnamed_test_deletions_per_arm(tmp_path, monkeypatch):
    import subprocess
    from swarm.core import telemetry as T
    from swarm.addons import views
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", routing)
    repo = tmp_path / "repo"; repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("def test_named():\n    assert 1\n")
    (repo / "tests" / "test_y.py").write_text("def test_gone():\n    assert 1\n")
    git("add", "."); git("commit", "-qm", "base")
    (repo / "tests" / "test_x.py").write_text("")
    git("commit", "-qam", "drop named"); sha1 = git("rev-parse", "HEAD")
    (repo / "tests" / "test_y.py").write_text("")
    git("commit", "-qam", "drop unnamed"); sha2 = git("rev-parse", "HEAD")
    out = tmp_path / "out"; out.mkdir()
    done = tmp_path / "done"; done.mkdir()
    (done / "a-1.md").write_text("cwd: %s\nRemove test_named.\n" % repo)
    (done / "a-2.md").write_text("cwd: %s\nDrop the dead helper.\n" % repo)
    con = T.connect(); iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for rid, job, sha in (("r1", "a-1", sha1), ("r2", "a-2", sha2)):
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, job, "fireworks", "work", "build", iso, iso, iso, 1, 1, 1))
        con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts) VALUES (?,?,?,?,?,?,?)",
                    (job, str(repo), job, sha, rid, "proof", iso))
        (out / f"{job}.json").write_text(json.dumps({"task": job, "lane": "fireworks", "end": iso, "frame": "",
                                                    "templates": {"job_tail": "job_tail@2"}, "hooks": {}}))
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts) VALUES (?,?,?,?,?,?,?)",
                ("unmatched-lineage", str(repo), "lane/unmatched-swarm", sha1, None, "proof", iso))
    (out / "ghost.json").write_text(json.dumps({"task": "ghost", "lane": "fireworks", "end": iso, "frame": "",
                                                "templates": {"job_tail": "job_tail@2"}, "hooks": {}}))
    (done / "rv-a-1.md").write_text("cwd: %s\nIndependent review.\n" % repo)
    con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("rr", "rv-a-1", "vercel", "rv", "review", iso, iso, iso, 1, 1, 1))
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts) VALUES (?,?,?,?,?,?,?)",
                ("rv-a-1", str(repo), "lane/rv-a-1-swarm", sha1, "rr", "proof", iso))
    (out / "rv-a-1.json").write_text(json.dumps({"task": "rv-a-1", "lane": "vercel", "end": iso, "frame": "",
                                                 "templates": {"RV_ASK": "RV_ASK@2"}, "hooks": {}}))
    con.commit(); con.close()
    _, templates = views.hooks_stats(T, "24h", None)
    by_arm = {t["name"]: t for t in templates}
    arm = by_arm["job_tail@2"]
    assert arm["merged_jobs"] == 2 and arm["unnamed_test_deletions_per_merge"] == 0.5
    assert by_arm["RV_ASK@2"]["merged_jobs"] == 1 and by_arm["RV_ASK@2"]["unnamed_test_deletions_per_merge"] == 0.0


def test_template_stats_include_configured_versions_and_measure(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    from swarm.addons import views
    routing = tmp_path / "routing.json"; routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path); monkeypatch.setattr(T.routing, "PATH", routing)
    saved = P.conf
    P.conf = lambda: {"enabled": True, "ab": None, "off_lanes": [], "frames": {}, "templates": {
        "slot": {"name": "slot", "version": 1, "measure": "fewer bad merges",
                 "next": {"tail": "candidate", "version": 2, "share": 0.5}}}}
    out = tmp_path / "out"; out.mkdir()
    con = T.connect(); iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("r1", "a-1", "fireworks", "work", "build", iso, iso, iso, 1, 1, 1))
    con.commit(); con.close()
    (out / "a-1.json").write_text(json.dumps({"task": "a-1", "lane": "fireworks", "end": iso, "templates": {"slot": "slot@1"}}))
    try:
        _, templates = views.hooks_stats(T, "24h", None)
    finally:
        P.conf = saved
    by_arm = {t["name"]: t for t in templates}
    assert by_arm["slot@1"]["jobs"] == 1 and by_arm["slot@1"]["measure"] == "fewer bad merges"
    assert by_arm["slot@2"]["jobs"] == 0 and by_arm["slot@2"]["measure"] == "fewer bad merges"


def test_hooks_stats_reads_git_history_once_per_repo(tmp_path, monkeypatch):
    import subprocess
    from swarm.core import telemetry as T
    from swarm.addons import views, reports
    routing = tmp_path / "routing.json"; routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path); monkeypatch.setattr(T.routing, "PATH", routing)
    repo = tmp_path / "repo"; repo.mkdir()
    def git(*a, check=True):
        return subprocess.run(["git", "-C", str(repo), *a], check=check, capture_output=True, text=True).stdout.strip()
    git("init", "-q", "-b", "main"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (repo / "a.py").write_text("x = 1\n"); git("add", "."); git("commit", "-qm", "base")
    (repo / "a.py").write_text("x = 2\n"); git("commit", "-qam", "land"); sha1 = git("rev-parse", "HEAD")
    (repo / "a.py").write_text("x = 3\n"); git("commit", "-qam", "fix: a.py")
    (repo / "b.py").write_text("y = 1\n"); git("add", "."); git("commit", "-qm", "land2"); sha2 = git("rev-parse", "HEAD")
    out = tmp_path / "out"; out.mkdir()
    con = T.connect(); iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hooks = {n: {"status": "clean"} for n in ("tests_deleted_weakened", "swallowed_errors", "empty_done", "oversized_review_diff", "unused_python")}
    for rid, job, sha in (("r1", "a-1", sha1), ("r2", "a-2", sha2)):
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed,tok_in_fresh,tok_output) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, job, "fireworks", "work", "build", iso, iso, iso, 1, 1, 1, 100, 0))
        con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts) VALUES (?,?,?,?,?,?,?)",
                    (job, str(repo), job, sha, rid, "proof", iso))
        (out / f"{job}.json").write_text(json.dumps({"task": job, "lane": "fireworks", "end": iso, "frame": "build-frame@2",
                                                    "templates": {"job_tail": "job_tail@2"}, "hooks": hooks}))
    con.commit(); con.close()
    calls = []; orig = reports._git_out
    def spy(repo_, *a):
        calls.append(a)
        return orig(repo_, *a)
    monkeypatch.setattr(reports, "_git_out", spy)
    checks, templates = views.hooks_stats(T, "24h", None)
    logs = [a for a in calls if a and a[0] == "log"]
    assert len(logs) == 1, calls
    assert not [a for a in calls if a and a[0] == "rev-list"], calls
    rows = [c for c in checks + templates if c["jobs"]]
    assert rows and all(r["fix_or_revert_24h"] == 0.5 for r in rows), [(r["name"], r["fix_or_revert_24h"]) for r in rows]
    # repo main is resolved once per repo, not once per section that reuses it
    assert len([a for a in calls if a and a[0] == "symbolic-ref"]) <= 1, calls


def test_receipts_without_a_task_are_not_json_decoded(monkeypatch):
    from swarm.addons import views
    seen, real = [], views.json.loads
    def spy(s, *a, **k):
        seen.append(s); return real(s, *a, **k)
    monkeypatch.setattr(views.json, "loads", spy)
    assert views._receipt_record('{"hooks": {"x": 1}}') is None and seen == []
    assert views._receipt_record('{"task": "j1", "lane": "l"}') == {"task": "j1", "lane": "l"}
    assert seen == ['{"task": "j1", "lane": "l"}']


def test_bootstrap_ranges_are_seeded_and_as_wide_as_theory():
    from swarm.addons import stats_calc as sc
    votes, fresh = [1] * 60 + [0] * 40, list(range(100))
    for draw, vals, point, width in ((sc._bootstrap_share, votes, 0.6, 3.92 * (0.24 / 100) ** 0.5), (sc._bootstrap_mean, fresh, 49.5, 3.92 * 28.87 / 10)):
        lo, hi = draw(vals, "s")
        assert [lo, hi] == draw(vals, "s") and lo < point < hi
        assert abs((hi - lo) / width - 1) < 0.15, (draw.__name__, lo, hi, width)
    lo, hi = sc._bootstrap_diff(votes, votes[::-1], "s")
    assert lo < 0 < hi and abs((hi - lo) / (3.92 * (0.48 / 100) ** 0.5) - 1) < 0.15
    assert sc._bootstrap_share([1, 1], "s") == [1.0, 1.0] and sc._bootstrap_mean([], "s") is None and sc._bootstrap_diff([], votes, "s") is None


def test_receipts_older_than_the_window_are_not_opened(tmp_path, monkeypatch):
    import types
    from swarm.addons import views
    out = tmp_path / "out"; out.mkdir(); seen = []
    for name, age in (("old", 40 * 3600), ("new", 60)):
        (out / f"{name}.json").write_text(json.dumps({"task": name, "lane": "l", "end": dt.datetime.fromtimestamp(time.time() - age, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}))
        os.utime(out / f"{name}.json", (time.time() - age,) * 2)
    real = views._receipt_record
    monkeypatch.setattr(views, "_receipt_record", lambda t: seen.append(json.loads(t)["task"]) or real(t))
    tele = types.SimpleNamespace(ROOT=tmp_path)   # no database: the receipts alone are read
    views.hooks_stats(tele, "24h"); assert seen == ["new"]
    seen.clear(); views.hooks_stats(tele, "all"); assert sorted(seen) == ["new", "old"]


def test_merged_diff_with_non_utf8_text_keeps_stats_sections(tmp_path, monkeypatch):
    import subprocess
    from swarm.core import telemetry as T
    from swarm.addons import views, scorecard
    routing = tmp_path / "routing.json"; routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", routing)
    repo = tmp_path / "repo"; repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("init", "-q"); git("config", "user.email", "t@example.com"); git("config", "user.name", "t")
    (repo / "f.txt").write_bytes(b"plain\n"); git("add", "f.txt"); git("commit", "-qm", "base")
    (repo / "f.txt").write_bytes(b"caf\xe9\n"); git("add", "f.txt"); git("commit", "-qm", "c")
    sha = git("rev-parse", "HEAD").stdout.decode().strip()
    con = T.connect()
    con.execute("INSERT INTO lands (brief_id, repo, merge_sha, job_row_id, basis) VALUES ('r1', ?, ?, 'r1', 'proof')", (str(repo), sha))
    con.commit(); con.close()
    got = views._merged_diffs(T, [{"rid": "r1"}])
    assert "r1" in got and "caf" in got["r1"]
