"""ASKS 998: a proof landing whose job changed nothing, or whose commit already landed under another brief, is recorded
as 'no change' or 'duplicate' (lands.outcome) and no longer counts as landed (jobs.landed)."""
import datetime as dt
import pathlib
import tempfile

from conftest import git, mkrepo

NOW = dt.datetime(2099, 12, 27, 2, 0, tzinfo=dt.timezone.utc)


def _root(repo):
    root = pathlib.Path(tempfile.mkdtemp()) / "root"; (root / "done").mkdir(parents=True)
    return root


def _job(con, job, brief, head, base, ended="2099-12-26T01:00Z"):
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES (?,?,?,1,?,?,?)", (job, job, brief, head, base, ended))


def test_a_job_that_changed_nothing_is_no_change_not_landed(tmp_path):
    from swarm.core import telemetry
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    base = git(repo, "rev-parse", "main").strip()
    git(repo, "checkout", "-q", "main")
    (repo / "m.txt").write_text("m\n"); git(repo, "add", "m.txt"); git(repo, "commit", "-qm", "main moves on")
    git(repo, "checkout", "-q", "lane/foo-swarm"); git(repo, "merge", "-q", "--ff-only", "main")   # the branch picks up the moved main and no commit of its own
    git(repo, "checkout", "-q", "main")
    db = tmp_path / "telemetry.db"; con = telemetry.connect(path=db)
    _job(con, "foo", "foo", base, base); con.commit()
    assert telemetry.credit_lands(con, root=_root(repo), now=NOW, briefs=["foo"], cwds={"foo": str(repo)}) == 1
    con.commit()
    assert con.execute("SELECT landed FROM jobs WHERE id='foo'").fetchone() == (0,)
    assert con.execute("SELECT outcome FROM lands WHERE brief_id='foo'").fetchone() == ("no change",)
    con.close()


def test_a_commit_that_already_landed_under_another_brief_is_a_duplicate(tmp_path):
    from swarm.core import telemetry
    con = telemetry.connect(path=tmp_path / "telemetry.db")
    _job(con, "foo", "foo", "abc", "base0"); _job(con, "bar", "bar", "abc", "base0", "2099-12-26T02:00Z")
    con.execute("INSERT INTO lands (brief_id, repo, branch, merge_sha, job_row_id, basis, ts, proof_ts) VALUES ('foo','/r','lane/foo-swarm','abc','foo','proof','2099-12-26T01:00Z','2099-12-26T01:00Z')")
    con.commit()
    assert telemetry._outcome(con, "bar", ("bar", "bar", 1, "abc", "base0"), set()) == "duplicate"
    assert telemetry._outcome(con, "baz", ("baz", "baz", 1, "def", "base0"), set()) is None
    assert telemetry._outcome(con, "qux", ("qux", "qux", 1, "base0", "base0"), set()) == "no change"
    con.close()
