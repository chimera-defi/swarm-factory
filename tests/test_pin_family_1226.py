"""Model-family pins survive relaning; merged briefs inherit their parts' pin and family."""
import pathlib

from swarm.core import pools


def _lanes():
    return {"ds": {"model": "prov/deepseek-x", "models": ["prov/exact-deepseek"]},
            "other": {"model": "prov/intellect-y"}}


def test_model_family_gate_matches_family_exact_ids_and_no_pin():
    from swarm.core import claim
    saved = pools.R.get("lanes")
    pools.R["lanes"] = _lanes()
    try:
        assert claim._model_family_ok("ds", "") is True
        assert claim._model_family_ok("ds", "deepseek") is True          # family name inside the lane model
        assert claim._model_family_ok("ds", "exact-deepseek") is True    # exact id from the lane models list
        assert claim._model_family_ok("other", "deepseek") is False      # wrong family
        assert claim._model_family_ok("other", "") is True
    finally:
        pools.R["lanes"] = saved or {}


def test_merged_text_inherits_the_parts_model_family_and_strictest_pin():
    from swarm.core.landing import batch
    items = []
    for tid in ("sw-a", "sw-b"):
        p = pathlib.Path(f"/q/{tid}.md")
        items.append((p, f"cwd: /r\nlane: any\nmodel: deepseek\nby: a\nFix {tid}.\n",
                      {"lane": "any", "model": "deepseek", "by": "a"}, f"Fix {tid}.\n"))
    text = batch._merged_text("/r", items, None)
    assert "lane: any\n" in text and "model: deepseek\n" in text
    assert ". sw-a" in text and ". sw-b" in text


def test_merged_text_keeps_conflicting_families_apart_and_a_pinned_lane_strictest():
    from swarm.core.landing import batch
    items = [(pathlib.Path("/q/sw-a.md"), "t", {"lane": "any", "model": "deepseek"}, "Fix a.\n"),
             (pathlib.Path("/q/sw-b.md"), "t", {"lane": "ds", "model": "claude"}, "Fix b.\n")]
    text = batch._merged_text("/r", items, None)
    assert text.splitlines()[1] == "lane: ds"
    assert "model:" not in text[:120]
    assert ". sw-a" in text and ". sw-b" in text


def test_review_fixes_inherit_the_build_brief_pin_and_model_family(tmp_path):
    import datetime as dt
    import types
    from swarm.addons import operator
    from swarm.core.landing import ready
    for d in ("out", "done", "queue", "taken", "queue-merged", "queue-parked"):
        (tmp_path / d).mkdir()
    (tmp_path / "out" / "rv-a-1.fw.log").write_text("Review of the branch:\nFix it.\nVERDICT: fix first\n")
    dt.datetime.now(dt.timezone.utc).timestamp()
    (tmp_path / "done" / "rv-a-1.md").write_text("cwd: /tmp\nlane: ds\nmodel: deepseek\nReview the branch.\n")
    added = []
    git = lambda repo, *a: ".git" if "--git-common-dir" in a else ("abc" if "--verify" in a else "")
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, FIX_DAYS=7, FIX_PER_RUN=5,
        land_ready=types.SimpleNamespace(review_outcome=ready.review_outcome, wants_fix=ready.wants_fix,
                                         dropped_branches=lambda root: set(), listing=ready.listing,
                                         starting=ready.starting, base_of=lambda repo: "main", git=git),
        landed_branch=lambda repo, branch: False,
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        swarm=lambda *a: (0, ""),
    )
    operator.review_fixes({}, env=env)
    assert added and added[0][0] == "fx-a-1"
    text = added[0][1]
    assert "\nlane: ds\n" in text and "\nmodel: deepseek\n" in text, text


def test_groom_small_keeps_different_model_families_apart(swarm_stack, tmp_path, monkeypatch):
    import os
    import time
    from conftest import lane, mkrepo
    monkeypatch.setenv("SWARM_COPY_ACTS", "1")
    st = swarm_stack({"plain": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import groom
    (st.root / "queue-merged").mkdir()
    repo = mkrepo(tmp_path / "repo")

    def brief(tid, model):
        p = st.root / "queue" / f"{tid}.md"
        p.write_text(f"cwd: {repo}\nlane: any\nby: alice\nmodel: {model}\nFix {tid}; REPORT: result.\n")
        os.utime(p, (time.time() - 120,) * 2)

    brief("sw-a", "deepseek")
    brief("sw-b", "deepseek")
    brief("sw-c", "claude")
    groom.groom(st.root, False, {})
    got = sorted(p.stem for p in (st.root / "queue").glob("*.md"))
    carriers = [t for t in got if t.startswith("merged-sw-")]
    assert len(carriers) == 1 and "sw-c" in got and "sw-a" not in got and "sw-b" not in got, got
    text = (st.root / "queue" / f"{carriers[0]}.md").read_text()
    assert "model: deepseek\n" in text and ". sw-a" in text and ". sw-b" in text and "sw-c" not in text
