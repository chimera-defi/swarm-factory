# merged from test_upgrade_holds_1228.py
"""HOLDS.tsv hold pairing across restarts and merged->running / held-start lines in status."""
import os
import subprocess
import time

from swarm.core import release


def _now():
    return time.mktime(time.strptime("2026-12-28T12:00:00Z", "%Y-%m-%dT%H:%M:%SZ")) - time.timezone


def _git(repo, *a, ts=None, check=True):
    env = {**os.environ}
    if ts is not None:
        d = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(ts))
        env.update(GIT_AUTHOR_DATE=d, GIT_COMMITTER_DATE=d)
    return subprocess.run(["git", "-C", str(repo), *a], check=check, capture_output=True, text=True, env=env).stdout.strip()


def _repo(tmp_path, now):
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "a@b"); _git(repo, "config", "user.name", "a")
    (repo / "f").write_text("0\n"); _git(repo, "add", "f"); _git(repo, "commit", "-qm", "base", ts=now - 7200)
    merges = []
    for i, ts in enumerate((now - 1800, now - 960, now - 900, now - 120)):
        _git(repo, "checkout", "-q", "-b", f"b{i}", "main")
        (repo / f"f{i}").write_text(f"{i}\n"); _git(repo, "add", f"f{i}"); _git(repo, "commit", "-qm", f"b{i}", ts=ts - 30)
        _git(repo, "checkout", "-q", "main")
        _git(repo, "merge", "--no-ff", "-q", "-m", f"merge b{i}", f"b{i}", ts=ts)
        merges.append(_git(repo, "rev-parse", "HEAD"))
    return repo, merges


def test_holds_pair_across_a_restart_and_ignore_new_commits_before_the_first_start(tmp_path):
    now = _now()
    repo, merges = _repo(tmp_path, now)
    (repo / "releases").mkdir()
    d = repo / "DRAIN"; d.write_text("restart\n"); os.utime(d, (now - 360, now - 360))
    release.sync_hold(repo, now - 350)
    assert release.holds(repo)[-1][1:] == ["hold-on", "", "restart"]
    # the new service starts while DRAIN is still up, then the drain disappears: the open hold closes once
    release.mark_started(repo, now - 300)
    release.sync_hold(repo, now - 300)
    d.unlink()
    release.sync_hold(repo, now - 240)
    release.sync_hold(repo, now - 230)
    pairs = release.hold_pairs(release.holds(repo), now)
    assert pairs == [(now - 360, now - 240, "restart")], pairs
    # manual drain left open across a restart is closed by the new service when DRAIN is gone
    d.write_text("manual\n"); os.utime(d, (now - 120, now - 120))
    release.sync_hold(repo, now - 110)
    d.unlink()
    release.sync_hold(repo, now - 60)
    assert release.hold_pairs(release.holds(repo), now) == [(now - 360, now - 240, "restart"), (now - 120, now - 60, "manual")]
    # upgrade pairing: first start at now-600 holds merge_run only; wait_old predates it and is left out
    (repo / "releases" / "HOLDS.tsv").write_text(
        f"{release._hts(now - 600)}\tstart\t{merges[1][:12]}\t\n")
    lines = release.upgrade_lines(repo, now)
    assert lines[0] == ("upgrades today: 4 merged, 2 running (merged->running median 13 min, max 20), "
                        "1 waiting (oldest 2 min)"), lines
    assert lines[1] == "starts held today: 0 min", lines


def test_hold_line_clips_to_today_and_groups_reasons(tmp_path):
    root = tmp_path
    now = _now()
    day0 = now - 12 * 3600
    rows = [
        f"{release._hts(day0 - 300)}\thold-on\t\trestart",
        f"{release._hts(day0 + 600)}\thold-off\t\t",
        f"{release._hts(now - 300)}\thold-on\t\tmanual",
        f"{release._hts(now - 120)}\thold-off\t\t",
        f"{release._hts(now - 600)}\tstart\tdeadbeef0000\t",
    ]
    (root / "releases").mkdir(); (root / "releases" / "HOLDS.tsv").write_text("\n".join(rows) + "\n")
    line = release.upgrade_lines(root, now)[1]
    assert line == "starts held today: 13 min (restart 10 min x 1, manual 3 min x 1)", line


def test_no_log_prints_nothing(tmp_path):
    assert release.upgrade_lines(tmp_path, _now()) == []


def test_a_drain_lifted_before_the_next_runner_poll_still_leaves_a_hold_pair(tmp_path, monkeypatch):
    """A `swarm drain` then `swarm resume` between two runner polls must still record the hold: the CLI records at the
    places that write and remove DRAIN, not only when the runner's poll sees the file."""
    import argparse
    import swarm.cli as cli_mod
    monkeypatch.setattr(cli_mod, "ROOT", tmp_path)
    cli_mod.cmd_flag(argparse.Namespace(cmd="drain"))
    assert (tmp_path / "DRAIN").exists()
    cli_mod.cmd_flag(argparse.Namespace(cmd="resume"))
    assert not (tmp_path / "DRAIN").exists()
    rows = release.holds(tmp_path)
    kinds = [r[1] for r in rows if len(r) >= 2]
    assert kinds == ["hold-on", "hold-off"], kinds
    pairs = release.hold_pairs(rows, time.time())
    assert len(pairs) == 1 and pairs[0][2] == "manual", pairs
