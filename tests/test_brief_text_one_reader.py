"""One reader finds a job's brief text: the copies in notify, telemetry and history must agree with landing state."""
from swarm.core import notify, telemetry
from swarm.core.landing import state as landing_state


def _put(root, d, tid, text):
    (root / d).mkdir(parents=True, exist_ok=True)
    (root / d / f"{tid}.md").write_text(text)


def test_notify_brief_text_prefers_queue_merged_then_done(tmp_path):
    _put(tmp_path, "done", "bf-1", "done copy")
    assert notify.brief_text(tmp_path, "bf-1") == "done copy"
    _put(tmp_path, "queue-merged", "bf-1", "merged copy")
    assert notify.brief_text(tmp_path, "bf-1") == "merged copy"
    assert notify.brief_text(tmp_path, "missing") == ""


def test_telemetry_brief_text_at_prefers_done_then_taken(tmp_path):
    _put(tmp_path, "taken", "bf-2", "taken copy")
    assert telemetry.brief_text_at(tmp_path, "bf-2") == "taken copy"
    _put(tmp_path, "done", "bf-2", "done copy")
    assert telemetry.brief_text_at(tmp_path, "bf-2") == "done copy"
    assert telemetry.brief_text_at(tmp_path, "missing") == ""


def test_landing_state_brief_text_matches_the_copies(tmp_path):
    _put(tmp_path, "queue", "bf-3", "queued")
    assert landing_state.brief_text(tmp_path, "bf-3", dirs=("done", "taken", "queue")) == "queued"
    assert notify.brief_text(tmp_path, "bf-3") == landing_state.brief_text(tmp_path, "bf-3", dirs=("queue-merged", "done", "taken", "queue", "queue-parked"))
