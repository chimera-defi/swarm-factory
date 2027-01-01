import os, pathlib
from swarm.core.landing import ready
from swarm.core.paths import fit_id, review_stem_matches


def _brute(d, tid):
    names = [n[:-3] for n in os.listdir(d) if n.startswith("rv") and n.endswith(".md")]
    return sorted(s for s in names if review_stem_matches(s, tid, "rv-") or review_stem_matches(s, tid, "rv2-"))


def test_reviews_for_matches_bruteforce_and_indexes_long_families(tmp_path):
    d = tmp_path / "done"
    d.mkdir()
    fams = ["short-1", "with-cont", "x" * 60, "y" * 70, "z" * 95]
    stems = set()
    for fam in fams:
        for prefix in ("rv-", "rv2-"):
            stems.add(f"{prefix}{fam}")
            stems.add(f"{prefix}{fam}-cont")
            stems.add(f"{prefix}{fam}-retry1-rq")
            stems.add(fit_id(prefix, fam))
            stems.add(fit_id(prefix, fam, "-rq-rq"))
        stems.add(f"other-{fam}")
    for s in stems:
        (d / f"{s}.md").write_text("")
    stamp = d.stat().st_mtime_ns
    for tid in fams + ["unrelated", "x" * 59]:
        assert ready._reviews_for(d, stamp, tid) == _brute(d, tid)
    # a long family shortened with retry tails is still found
    long_fam = "z" * 95
    assert any(s.startswith("rv-") and s.endswith("-rq-rq") for s in ready._reviews_for(d, stamp, long_fam))
