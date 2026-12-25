"""Post-job checks, template versions and their stats sections."""
import datetime as dt
import json
import pathlib
import sys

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
    assert all(m["measure"] for m in hooks.list_checks())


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


def test_today_frames_unchanged_no_next_and_candidate_templates():
    raw = json.loads((REPO / "frames.json").read_text())
    for k in ("build", "build-good", "rv", "scan", "plan"):
        assert "next" not in raw[k]
    assert raw["build"]["head"].startswith("Do the work directly")
    assert raw["build"]["tail"] == "Run the named check once and state the verdict in under 20 lines."
    with_next = json.loads(json.dumps(raw))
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
