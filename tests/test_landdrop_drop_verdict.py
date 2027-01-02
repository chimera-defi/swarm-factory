"""A landdrop job whose report already gave the drop verdict is closed as swarm drop does, not retried as a no-op."""
import pathlib

from conftest import lane, point_root


def test_a_noop_job_with_a_drop_verdict_report_is_closed_and_recorded(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    root = st.root
    run = st.load("run")
    import swarm.core.worker as _w
    point_root(root, run, _w)
    (root / "done" / "j1.md").write_text(
        f"cwd: {tmp_path}\nlane: any\nLand or close unmerged code on lane/x-swarm. Decide: port or confirm already superseded.\n")
    (root / "out" / "j1.plain.log").write_text(
        "Done. Branch already superseded on main; nothing ported; branches kept.\n")
    (root / "STATUS.tsv").write_text("00:00Z\tplain\tj1\tnoop\tcommits=1 sha=abc\n")
    task = {"id": "j1", "cwd": str(tmp_path), "brief": "Land or close unmerged code on lane/x-swarm. Decide: port or confirm already superseded.\n",
            "opts": {}, "file": root / "done" / "j1.md"}
    assert _w.report_drop_verdict(task, "j1.plain.log")
    assert _w.drop_source_branch(task) == "lane/x-swarm"
    assert _w.close_drop_report_job(task, "plain", "j1.plain.log") is True
    rows = [l.split("\t") for l in (root / "STATUS.tsv").read_text().splitlines()]
    assert any(r[2] == "j1" and r[3] == "dropped" for r in rows), rows
    drops = (root / "dropped.tsv").read_text()
    assert "lane/x-swarm" in drops and "superseded" in drops.lower(), drops
    assert not (root / "queue" / "j1-retry.md").exists()
    assert run.requeue_once(task, "Previous attempt ended noop; satisfy it before ok.") is True
    assert not (root / "queue" / "j1-retry.md").exists()


def test_a_running_brief_in_taken_is_closed_and_left_for_the_finish_move(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    root = st.root
    run = st.load("run")
    import swarm.core.worker as _w
    point_root(root, run, _w)
    (root / "taken" / "j2.md").write_text(
        f"cwd: {tmp_path}\nlane: any\nLand or close unmerged code on lane/y-swarm. Decide: port or confirm already superseded.\n")
    (root / "out" / "j2.plain.log").write_text("Verdict: drop. Already superseded on main; nothing ported.\n")
    (root / "STATUS.tsv").write_text("00:00Z\tplain\tj2\tnoop\tcommits=1 sha=abc\n")
    task = {"id": "j2", "cwd": str(tmp_path), "brief": "Land or close unmerged code on lane/y-swarm.",
            "opts": {}, "file": root / "taken" / "j2.md"}
    assert _w.close_drop_report_job(task, "plain", "j2.plain.log") is True
    assert any(r[2] == "j2" and r[3] == "dropped" for r in (l.split("\t") for l in (root / "STATUS.tsv").read_text().splitlines()))
    assert "lane/y-swarm" in (root / "dropped.tsv").read_text()
    assert (root / "taken" / "j2.md").exists() and not (root / "done" / "j2.md").exists()


def test_a_negated_already_done_or_do_not_drop_report_is_not_a_drop_verdict(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    root = st.root
    run = st.load("run")
    import swarm.core.worker as _w
    point_root(root, run, _w)
    task = {"id": "j3", "cwd": str(tmp_path), "brief": "Land or close unmerged code on lane/z-swarm.",
            "opts": {}, "file": root / "done" / "j3.md"}
    for text in ("Branch is not already superseded on main; nothing ported.",
                 "Branch is not already on main; no code ported.",
                 "Verdict: land; do not drop the branch."):
        (root / "out" / "j3.plain.log").write_text(text + "\n")
        assert _w.report_drop_verdict(task, "j3.plain.log") is None, text
