"""A schedule key removed from the config must not keep its old value in a running runner."""
import json, os, pathlib

from conftest import lane


def test_a_removed_schedule_key_falls_back_to_its_default(swarm_stack, tmp_path):
    swarm_stack({"plain": lane()})
    from swarm.app import runner
    run = runner()
    path = pathlib.Path(os.environ["SWARM_ROUTING"])
    cfg = json.loads(path.read_text()); before = run.PROGRESS_WINDOW
    cfg["schedule"]["progress_window_s"] = 7
    path.write_text(json.dumps(cfg)); run.reload_routing()
    assert run.PROGRESS_WINDOW == 7
    del cfg["schedule"]["progress_window_s"]
    path.write_text(json.dumps(cfg)); run.reload_routing()
    assert "progress_window_s" not in run.S and run.PROGRESS_WINDOW == before
