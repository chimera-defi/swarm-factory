"""STATUS.tsv row shapes whose job names or prose carried 402.

Hermetic: the alert scan gets injected rows; the runner gets a fake opencode binary. No network,
model, Telegram or live-state calls.
"""
import time

import pytest
import types

from conftest import healthy_host, lane, mkrepo
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, states, worker_once

# The 402-bearing job names and review prose are the regression input.
FALSE_402_STATUS_ROWS = [
    "23:40Z\tprime\tasks12-gaps-12221515-s1\toffload failed, needs host\tfail rc=1\tbox-tokens in=9993 out=546 cache=29440 cr=29440 cw=0 reason=402 model=prime/test variant=low gen_ms=6246 gen_tok=546 t0=1797982790\t2026-12-22T23:40Z",
    "00:04Z\tfireworks\tfx-fail-402-stop-1226\tok\tcommits=1 sha=0123abc dirty=0 model=fireworks/test patch=/tmp/swarm/out/fx-fail-402-stop-1226.patch\t546s\tfx-fail-402-stop-1226.fireworks.log\t2026-12-26T00:04Z",
    "00:27Z\tvercel\tres-fx-fail-402-stop-1226\tok\tcommits=2 sha=2345def dirty=0 model=vercel/test patch=/tmp/swarm/out/res-fx-fail-402-stop-1226.patch\t664s\tres-fx-fail-402-stop-1226.vercel.log\t2026-12-26T00:27Z",
    "00:43Z\tvercel\trv-res-fx-fail-402-stop-1226\treviewed\tland — the diff fixes the 402 live-probe bypass and graceful-restart kill-at-limit, and the one cause-overwrite hole is now fixed.\t235s\trv-res-fx-fail-402-stop-1226.vercel.log\t2026-12-26T00:43Z",
    "08:17Z\tcodex\tasknext-402-1226\tok\tno branch, applied live\t28s\tasknext-402-1226.codex.log\t2026-12-26T08:17Z",
    "08:24Z\tfireworks\tfx-936-402-prose-1226\tok\tcommits=1 sha=3456abc dirty=0 model=fireworks/test patch=/tmp/swarm/out/fx-936-402-prose-1226.patch\t383s\tfx-936-402-prose-1226.fireworks.log\t2026-12-26T08:24Z",
    "08:27Z\tvercel\trv-fx-936-402-prose-1226\tsandbox\tssh\tjob13.aa2bf6cd4c5e68e1.rv-fx-936-402-prose-1226\trc=0\t2026-12-26T08:27Z",
    "08:27Z\tvercel\trv-fx-936-402-prose-1226\treviewed\tdrop — branch changes behaviour without updating `REQUIREMENTS.md` row 173 (drop until the branch updates it).\t141s\trv-fx-936-402-prose-1226.vercel.log\t2026-12-26T08:27Z",
]
FALSE_ROWS = [line.split("\t") for line in FALSE_402_STATUS_ROWS]
GENUINE_402_ROW = "09:00Z\tzen\tjob9\tfail rc=1\tHTTP 402 insufficient credit\t12s\tjob9.zen.log\t2026-12-26T09:00Z".split("\t")


def test_replayed_402_status_rows_raise_no_depleted_alert_but_a_real_402_does(tmp_path):
    from swarm.core import state as core_state

    (tmp_path / "queue").mkdir()
    rows = FALSE_ROWS + [GENUINE_402_ROW]
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        sw=types.SimpleNamespace(status_rows=lambda h: rows),
        run=lambda *a: (0, "active"),
        jload=lambda p, d: d,
    )

    out = core_state.watch_causes({}, now=1_700_000_000, env=env)

    credits = {k: v for k, v in out.items() if k.startswith("credits:")}
    assert credits == {"credits:zen": "swarm: zen credits depleted (STATUS last 2 h); top up"}


def test_rows_inside_process_error_lines_do_not_read_as_quota_or_provider_errors(swarm_stack):
    stack = swarm_stack({
        "codex": lane(tool="codex", model="test/model", gateway="zen", cap=1, billing="payg"),
        "opencode": lane(tool="opencode", model="test/model", gateway="zen", cap=1),
        "hamster": lane(tool="hamster", model="test/model", gateway="zen", cap=1),
    })
    run = stack.load("run")
    raw_errs = run.tool_errors("\n".join(FALSE_402_STATUS_ROWS), "hamster", "test/model")
    assert not run.OUTAGE.search(raw_errs) and not run.PROVIDER_ERR.search(raw_errs)

    for line in FALSE_402_STATUS_ROWS:
        text = "Error: " + line
        task = {}
        assert not run.quota_check(task, "codex", text, 1, "test/model"), line
        assert "quota_line" not in task and "lane_hold" not in task
        errs = run.tool_errors(text, "opencode", "test/model")
        assert not run.OUTAGE.search(errs), line
        assert not run.PROVIDER_ERR.search(errs), line

    assert run.quota_check({}, "codex", "Error: HTTP 402 insufficient credit", 1, "test/model")
    assert run.quota_check({}, "codex", "Error: statusCode=402 payment required", 1, "test/model")
    assert run.OUTAGE.search(run.tool_errors("Error: HTTP 500 Internal Server Error", "opencode", "test/model"))
    assert run.PROVIDER_ERR.search(run.tool_errors("Error: HTTP 429 Too Many Requests", "opencode", "test/model"))


def test_replayed_402_rows_do_not_pause_provider_or_lane_but_a_real_402_holds(swarm_stack, fake_bin, tmp_path, monkeypatch):
    stack = swarm_stack({"payg": lane(tool="opencode", model="test/model", gateway="zen", cap=1, billing="payg")})
    root, run = boot(stack, fake_bin)
    healthy_host(monkeypatch, run, stack.load("swarm.boxes.offload"))
    repo = mkrepo(tmp_path / "repo")
    replay_text = "\n".join(FALSE_402_STATUS_ROWS)

    fake_opencode(fake_bin, "cat <<'EOF'\n" + replay_text + "\nEOF\nexit 1\n")
    put_brief(root / "queue", "replay-402", repo, "Report the regression input.\n")
    worker_once(run, root, "payg")

    assert "fail rc=1" in states(run, "replay-402"), rows_for(run, "replay-402")
    assert "quota" not in states(run, "replay-402") and "outage" not in states(run, "replay-402")
    assert not run.pools.paused, run.pools.paused
    assert not run.pools.hold_causes, run.pools.hold_causes
    assert not [k for k in run.pools.backoff if k.endswith("-outage")], run.pools.backoff
    assert not run.pools.lane_stops, run.pools.lane_stops

    fake_opencode(fake_bin, 'echo "Error: HTTP 402 insufficient credit"\nexit 1\n')
    put_brief(root / "queue", "real-402", repo, "Report the regression input.\n")
    worker_once(run, root, "payg")

    assert "quota" in states(run, "real-402"), rows_for(run, "real-402")
    assert run.pools.hold_active("payg", time.time()), (run.pools.paused, run.pools.hold_causes)
    assert run.pools.hold_causes.get("payg") == "balance-lane"
    assert run.pools.paused["payg"] > time.time() + 4 * 3600


@pytest.mark.parametrize("line", ["Error: HTTP 402 insufficient credit", "Error: statusCode=402 payment required"])
def test_a_paid_lane_402_holds_as_balance_for_five_hours_whatever_the_wording(swarm_stack, fake_bin, tmp_path, monkeypatch, line):
    stack = swarm_stack({"payg": lane(tool="opencode", model="test/model", gateway="zen", cap=1, billing="payg")})
    root, run = boot(stack, fake_bin)
    healthy_host(monkeypatch, run, stack.load("swarm.boxes.offload"))
    repo = mkrepo(tmp_path / "repo")
    fake_opencode(fake_bin, f'echo "{line}"\nexit 1\n')
    put_brief(root / "queue", "real-402", repo, "Report the regression input.\n")
    worker_once(run, root, "payg")
    assert run.pools.hold_causes.get("payg") == "balance-lane", (run.pools.paused, run.pools.hold_causes)
    assert run.pools.paused["payg"] > time.time() + 4 * 3600
