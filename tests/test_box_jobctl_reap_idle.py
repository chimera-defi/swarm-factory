import os
import subprocess
from pathlib import Path

JOBCTL = Path(__file__).resolve().parents[1] / "examples" / "ssh-server" / "jobctl"


def test_reap_tracks_idle_desk_leases_across_runs(tmp_path):
    fake = """
clean() { return 0; }
wipe() { echo "$1"; }
date() { echo "$NOW"; }
pgrep() { [[ "$2" == "$BUSY" ]]; }
"""
    conf = tmp_path / "conf"
    conf.write_text('JOB_USERS="job1 job2 job3 job4"\nDESK_USERS="job5 job6 job7 job8"\n')
    script = (JOBCTL.read_text()
              .replace("STATE=/run/jobctl", 'STATE="${STATE:-/run/jobctl}"')
              .replace("CONF=/etc/jobctl.conf", 'CONF="${CONF:-/etc/jobctl.conf}"')
              .replace('case "${1:-}" in', fake + 'case "${1:-}" in', 1))

    def lease(user, issued, until=5000, token="abc"):
        path = tmp_path / f"{user}.lease"
        path.write_text(f"{until} {token}\n")
        os.utime(path, (issued, issued))

    def reap(now, busy=""):
        env = dict(STATE=str(tmp_path), CONF=str(conf), NOW=str(now), BUSY=busy)
        return subprocess.run(["bash", "-c", script, "jobctl", "reap"], env=env,
                              capture_output=True, text=True, check=True).stdout.split()

    lease("job1", 100, until=2000)  # detached swarm result
    lease("job5", 100)
    lease("job6", 100)
    lease("job7", 100)
    lease("job8", 1000, until=1010)
    assert reap(1000) == []
    assert reap(1100, busy="job6") == []
    lease("job7", 1100, token="def")
    assert reap(1200) == []
    assert reap(1599) == []
    assert reap(1600) == ["job5", "job8"]
    assert reap(1799) == []
    assert reap(1800) == ["job6", "job7"]
    assert reap(2000) == ["job1"]
    assert not list(tmp_path.glob("*.lease"))
    assert not list(tmp_path.glob("*.idle"))
