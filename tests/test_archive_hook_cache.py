"""The hook's read cache: archiving still happens, a repeat with unchanged inputs moves nothing, a ref put back is seen again."""
from conftest import git, lane, mkrepo
from swarm.core.landing import archive as A


def _swarm(swarm_stack):
    st = swarm_stack({"plain": lane()})
    return mkrepo(st.root)


def _job(root, tid):
    name = f"lane/{tid}-swarm"
    git(root, "checkout", "-q", "-b", name, "main")
    (root / f"{tid}.txt").write_text(tid)
    git(root, "add", f"{tid}.txt")
    git(root, "commit", "-qm", tid)
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", "-m", f"land {tid}", name)
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write(f"2026-01-01T00:00Z\tplain\t{tid}\tok\t\n")


def _ref(root, name):
    return git(root, "rev-parse", "-q", "--verify", name, check=False).strip()


def test_hook_read_cache_archives_repeats_nothing_and_sees_a_ref_put_back(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "done")
    out = A.hook(root, R={})
    assert out and _ref(root, "refs/archive/lane/done-swarm") and not _ref(root, "refs/heads/lane/done-swarm")
    again = A.hook(root, R={})   # unchanged inputs: the cached pass moves nothing and says so
    assert again == ""
    sha = git(root, "rev-parse", "refs/archive/lane/done-swarm").strip()
    git(root, "update-ref", "refs/heads/lane/done-swarm", sha)
    git(root, "update-ref", "-d", "refs/archive/lane/done-swarm")
    back = A.hook(root, R={})   # the moved ref is not answered from the cache
    assert back and _ref(root, "refs/archive/lane/done-swarm") and not _ref(root, "refs/heads/lane/done-swarm")
