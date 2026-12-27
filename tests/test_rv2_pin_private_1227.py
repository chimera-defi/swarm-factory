"""A second-review model pin must name lanes that may take that repo: a pin whose whole
model family is public-only for a private repo starves the review forever (claim refuses
model_family on every other lane, public-only on its own), so the pin is dropped; a public
repo keeps it."""
import os
import time

from conftest import lane, mkrepo, point_root


def _put(queue, name, cwd, body, extra=""):
    f = queue / f"{name}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{extra}{body}\n")
    os.utime(f, (time.time() - 60,) * 2)
    return f


def test_a_private_repo_drops_a_second_review_pin_whose_family_is_public_only(swarm_stack, tmp_path):
    stack = swarm_stack({
        "subq": lane(model="test/subq", privacy="public", cap=1),
        "other": lane(model="test/other", privacy="any", cap=1),
    })
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    repo = mkrepo(tmp_path / "unlisted-repo")   # unlisted: private
    f = _put(root / "queue", "rv2-supply-unlisted-repo", repo,
             "Second review.\n", extra="model: subq\npri: 7\n")
    assert run.take("subq") is None, "public-only lane must refuse the private repo review"
    text = f.read_text()
    assert "model:" not in text[:120], f"the unusable pin must be dropped, got: {text[:120]!r}"
    task = run.take("other")
    assert task and task["id"] == "rv2-supply-unlisted-repo", "the unpinned review is claimable by any lane"


def test_a_public_repo_keeps_the_pin_and_only_its_family_takes_it(swarm_stack, tmp_path):
    repos = {"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "pub")],
             "safe": [], "private": [], "shared_dirs": []}
    stack = swarm_stack({
        "subq": lane(model="test/subq", privacy="public", cap=1),
        "other": lane(model="test/other", privacy="any", cap=1),
    }, repos=repos)
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    repo = mkrepo(tmp_path / "pub")
    f = _put(root / "queue", "rv2-supply-pub", repo,
             "Second review.\n", extra="model: subq\npri: 7\n")
    assert f.exists()
    assert "model: subq" in f.read_text()[:120], "a public repo keeps the pin"
    assert run.take("other") is None, "another family must not take the pinned review"
    task = run.take("subq")
    assert task and task["id"] == "rv2-supply-pub", "the family lane takes it"
