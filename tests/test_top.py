"""swarm top: stops come first, every section renders, and one unreadable or empty source does not blank the screen."""
import datetime as dt
import json

from swarm import cli
from swarm.addons import top


def test_reasons_group_into_a_few_words():
    assert top.short_reason("quota window: meter 93% used") == "out of quota"
    assert top.short_reason("degraded: weekly quota used up") == "out of quota"
    assert top.short_reason("quota window hold until 12-28 09:09Z") == "held until 09:09Z"
    assert top.short_reason("tuner 2->0 (by hand)") == "by hand"
    assert top.short_reason("parked (provider park 30m)") == "parked"


def test_top_of_an_empty_swarm(tmp_path, monkeypatch, capsys):
    for d in ("queue", "taken", "done", "live"):
        (tmp_path / d).mkdir()
    (tmp_path / "DRAIN").write_text("")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setitem(top.PULSE, "ROOT", tmp_path)
    monkeypatch.setattr(top, "service_state", lambda unit: "inactive")
    monkeypatch.setattr(cli._telemetry, "ROOT", tmp_path)
    cli._telemetry.connect().close()
    d = top.collect(root=tmp_path, extra_stops=["", "held: a test hold"])
    assert d["stops"][0].endswith("is inactive: nothing starts")
    assert d["stops"][1] == "held: a test hold"
    assert d["running"] == 0 and d["queued"] == 0 and d["jobs_24h"] == 0
    json.dumps(d)
    text = top.render(d, width=100)
    titles = [l.split()[0] for l in text.splitlines() if l[:1].isupper()]
    assert titles == ["SWARM", "STOPS", "PULSE", "LANES", "SERVERS", "LANDING", "BACKFILL", "EVALS"]
    assert max(map(len, text.splitlines()[:2] + text.splitlines()[3:])) <= 100
    assert "\x1b" not in text and "\x1b[1m" in top.render(d, color=True)


def test_a_hold_stops_a_lane_with_cap_and_a_broken_reading_is_no_reading():
    d = dict(queued=0, lanes={}, landing=dict(needs_owner=0, holds=[]), servers=dict(job_server=None, job_server_expected=True))
    got = top.stops(d, routed=[dict(lane="a", cap=5, reason="quota window hold until 12-28 09:09Z")], stalled=[], done={}, unit="u", service="active",
                    halted=False, drain=False, undeployed=0, unrecorded=0, idle={}, stuck=0, extra=[])
    assert got == ["lanes held until: 09:09Z a", "job server: no reading"]
    now = dt.datetime.now(dt.timezone.utc)
    for seen in (None, {}, {"at": None}, dict(at=0, load15=None, cores=1, mem=1, disk_used=1)):
        assert top._job_server(seen, now) is None
    assert top._job_server(dict(at=now.timestamp(), load15=1, cores=2, mem=3, disk_used=4), now)["age_min"] == 0


def test_waiting_work_and_holds_are_stops():
    d = dict(queued=3, lanes={"a": dict(cap=1)}, landing=dict(needs_owner=2, holds=[
        dict(repo="app", owner="o", why="review first", branches=["x"]), dict(repo="app", owner="o", why="other", branches=["y"]),
        dict(repo="idle", owner="o", why="nothing waits", branches=[])]), servers=dict(job_server=None, job_server_expected=False))
    routed = [dict(lane="b", cap=0, reason="tuner 2->0 (by hand)"), dict(lane="c", cap=0, reason="tuner 1->0 (by hand)"), dict(lane="a", cap=1, reason="x")]
    got = top.stops(d, routed=routed, stalled=[dict(id="j", lane="a", age_min=20)], done=dict(n=2, after_h=6), unit="u", service="active", halted=True, drain=False,
                    undeployed=1, unrecorded=0, idle={"a": dict(why="held: credit"), "z": dict(why="off")}, stuck=0, extra=[])
    assert got == ["STOP file present: nothing starts", "lanes off, by hand: b, c", "lane a idle: held: credit", "1 queued over 10 min with a free lane slot, oldest j (a, 20 min)",
                   "2 branches need an owner to land", "landing held on app by o (2 holds), 2 waiting: review first",
                   "2 finished jobs not landed after 6 h", "1 merges on main are not deployed (swarm deploy)"]
