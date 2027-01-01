# merged from test_read_only_repo_cap_1231.py
"""Read-only survey briefs write nothing to the checkout, so the per-repo writer cap must not serialize them; two writers still cap.

Hermetic: temp root, routing and repo; no live state.
Run: uv run --frozen python -m pytest tests/test_read_only_repo_cap_1231.py -q -p no:cacheprovider
"""
import os
import pathlib
import time

from conftest import healthy_host, lane, mkrepo, point_root


def _put(queue, name, cwd, body, extra="", age=60):
    f = pathlib.Path(queue) / f"{name}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{extra}{body}\n")
    os.utime(f, (time.time() - age,) * 2)
    return f


def test_read_only_survey_briefs_share_a_repo_while_writers_still_cap(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"one": lane(tool="opencode", model="1/m", gateway="g1", cap=2),
                      "two": lane(tool="opencode", model="2/m", gateway="g2", cap=2)})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    repo = mkrepo(tmp_path / "repo-ro")
    survey = "Read-only: change no repo, ledger or live file.\nList every caller and report what is there.\n"
    _put(root / "queue", "refill-1-1231", repo, survey, extra="frame: scan\n", age=600)
    assert run.take("one")["id"] == "refill-1-1231"
    _put(root / "queue", "refill-2-1231", repo, survey, extra="frame: scan\n", age=590)
    t = run.take("two")
    assert t and t["id"] == "refill-2-1231", "a read-only survey must not wait behind another read-only survey in the same checkout"
    _put(root / "queue", "w1", repo, "Edit a.py.\n", extra="paths: a.py\n", age=580)
    t = run.take("one")
    assert t and t["id"] == "w1", "a read-only survey must not take the repo's writer slot"
    _put(root / "queue", "w2", repo, "Edit b.py.\n", extra="paths: b.py\n", age=570)
    assert run.take("two") is None
    assert (root / "queue" / "w2.md").exists(), "the repo cap must still hold a second writer"


def test_a_brief_that_names_a_code_file_to_edit_still_counts_as_a_writer(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"one": lane(tool="opencode", model="1/m", gateway="g1", cap=2),
                      "two": lane(tool="opencode", model="2/m", gateway="g2", cap=2)})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    repo = mkrepo(tmp_path / "repo-w")
    _put(root / "queue", "w1", repo, "Read-only audit first, then edit a.py. Report only.\n", extra="paths: a.py\n", age=600)
    assert run.take("one")["id"] == "w1"
    _put(root / "queue", "w2", repo, "Edit b.py.\n", extra="paths: b.py\n", age=590)
    assert run.take("two") is None
    assert (root / "queue" / "w2.md").exists(), "a brief naming a code file must not bypass the repo cap"
