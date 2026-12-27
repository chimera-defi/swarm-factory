"""swarm status --providers: provider, model, billing, privacy, run/cap and state per lane, plus the free pool line and JSON rows."""
import argparse
import json
import time

from conftest import lane


def _lanes():
    return {
        "payg": lane(model="p/m-pay", gateway="gw-pay", billing="payg", cap=1),
        "free": lane(model="p/m-free", gateway="gw-free", billing="free", cap=1),
        "plan": lane(model="p/m-plan", gateway="gw-plan", billing="plan", cap=1),
        "promo": lane(model="p/m-promo", gateway="gw-promo", billing="promo", cap=1),
    }


def _rows(cli, conf):
    return cli.provider_entries(conf, {})


def test_billing_words_and_order(swarm_stack):
    st = swarm_stack(_lanes())
    cli = st.load("swarm.cli")
    rows = _rows(cli, cli.load())
    assert [r["free"] for r in rows] == ["free", "plan", "credit", "pay per use"]
    assert [r["lane"] for r in rows] == ["free", "plan", "promo", "payg"]


def test_on_lanes_first_inside_a_group(swarm_stack):
    lanes = {
        "off": lane(model="p/x", gateway="gw-x", cap=0, billing="plan"),
        "on": lane(model="p/y", gateway="gw-y", cap=1, billing="plan"),
    }
    st = swarm_stack(lanes)
    cli = st.load("swarm.cli")
    rows = _rows(cli, cli.load())
    assert [r["lane"] for r in rows] == ["on", "off"]
    assert rows[0]["state"] == "on" and rows[1]["state"] != "on"


def test_held_lane_shows_its_reason(swarm_stack):
    st = swarm_stack({"a": lane(model="p/m", gateway="gw-a", billing="plan", cap=1)})
    (st.root / "pauses.json").write_text(json.dumps({"holds": {"gw-a": time.time() + 3600}, "causes": {"gw-a": "quota"}}))
    cli = st.load("swarm.cli")
    rows = _rows(cli, cli.load())
    assert rows[0]["state"] == "held quota"


def test_provider_falls_back_to_gateway_and_provider_wins(swarm_stack):
    lanes = {
        "a": lane(model="vendor/model-a", gateway="gw-a", billing="plan", cap=1),
        "b": lane(model="vendor/model-b", provider="named", gateway="gw-b", billing="plan", cap=1),
    }
    st = swarm_stack(lanes)
    cli = st.load("swarm.cli")
    rows = {r["lane"]: r for r in _rows(cli, cli.load())}
    assert rows["a"]["provider"] == "gw-a" and rows["a"]["model"] == "model-a"
    assert rows["b"]["provider"] == "named"
    assert rows["a"]["private_repos"] == "yes"


def test_privacy_words(swarm_stack):
    lanes = {
        "a": lane(model="p/m", gateway="g1", billing="plan", privacy="public"),
        "b": lane(model="p/m", gateway="g2", billing="plan", privacy="safe"),
    }
    st = swarm_stack(lanes)
    cli = st.load("swarm.cli")
    rows = {r["lane"]: r for r in _rows(cli, cli.load())}
    assert rows["a"]["private_repos"] == "no" and rows["b"]["private_repos"] == "safe list"


def test_summary_line_counts(swarm_stack):
    lanes = {
        "free": lane(model="p/m", gateway="g1", billing="free", cap=3),
        "freeoff": lane(model="p/m", gateway="g4", billing="free", cap=0),
        "payg": lane(model="p/m", gateway="g2", billing="payg", cap=2),
        "off": lane(model="p/m", gateway="g3", billing="plan", cap=0),
    }
    st = swarm_stack(lanes)
    cli = st.load("swarm.cli")
    line = cli.free_pool_line(cli.load(), {"free": 2})
    assert line.startswith("free pool: 2/3 running, 1 of 2 lanes open; all providers and models: swarm status --providers")


def test_plain_status_has_summary_line(swarm_stack, capsys):
    st = swarm_stack(_lanes())
    cli = st.load("swarm.cli")
    cli.ROOT = st.root
    cli.cmd_status(argparse.Namespace(ids=None, json=False, all=False, providers=False))
    out = capsys.readouterr().out
    assert "free pool: 0/1 running, 1 of 1 lanes open; all providers and models: swarm status --providers" in out


def test_providers_flag_prints_table(swarm_stack, capsys):
    st = swarm_stack(_lanes())
    cli = st.load("swarm.cli")
    cli.ROOT = st.root
    cli.cmd_status(argparse.Namespace(ids=None, json=False, all=False, providers=True))
    out = capsys.readouterr().out
    assert "provider | model | free?" in out
    body = [l for l in out.splitlines() if " | " in l and not l.startswith("provider")]
    assert [l.split(" | ")[3] for l in body] == ["free", "plan", "promo", "payg"]
    assert body[0].split(" | ")[2] == "free" and body[3].split(" | ")[2] == "pay per use"


def test_json_has_same_provider_rows(swarm_stack, capsys):
    st = swarm_stack(_lanes())
    cli = st.load("swarm.cli")
    cli.ROOT = st.root
    cli.cmd_status(argparse.Namespace(ids=None, json=True, all=False, providers=False))
    snap = json.loads(capsys.readouterr().out)
    assert snap["providers"] == cli.provider_entries(cli.load(), cli.running_by_lane(cli.load()))
    assert [r["free"] for r in snap["providers"]] == ["free", "plan", "credit", "pay per use"]

def test_providers_flag_with_json_still_prints_json(swarm_stack, capsys):
    st = swarm_stack(_lanes())
    cli = st.load("swarm.cli")
    cli.ROOT = st.root
    cli.cmd_status(argparse.Namespace(ids=None, json=True, all=False, providers=True))
    snap = json.loads(capsys.readouterr().out)
    assert snap["providers"] == cli.provider_entries(cli.load(), cli.running_by_lane(cli.load()))
