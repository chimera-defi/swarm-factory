"""A report the brief asks for is work to land: the review gate and the landing train must agree, or it waits for a review nobody queued."""
from conftest import git, lane, mkrepo, point_root
from fixtures_land import make_branch


def test_a_requested_report_gets_a_review_and_an_unasked_one_does_not(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    from swarm.app import runner
    run = runner(); point_root(st.root, run)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "main").strip()
    br = make_branch(repo, "fx-slow", [("reports/slow-tests.md", "slow: test_a\n")])
    (st.root / "taken").mkdir(exist_ok=True)
    brief = st.root / "taken" / "fx-slow.md"
    brief.write_text(f"cwd: {repo}\nlane: any\n\nList the slow tests.\nREPORT: reports/slow-tests.md\n")
    assert run.reviewable_diff(str(repo), base, br, "fx-slow")
    assert run.reviewable_diff(str(repo), base, br, "fx-slow-cont"), "a continuation reads its job's brief"
    brief.write_text(f"cwd: {repo}\nlane: any\n\nList the slow tests.\n")
    assert not run.reviewable_diff(str(repo), base, br, "fx-slow")
