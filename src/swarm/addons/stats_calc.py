"""The seeded bootstrap math behind the `swarm stats` confidence ranges: one seed gives one range, and the draws use the
standard library's own samplers (a resampled yes/no share is one binomial draw), so a report costs well under a second."""
from __future__ import annotations

import random

MATURE_AFTER_S, BOOTSTRAP_N = 6 * 3600, 2000


def _quantile(sorted_vals, q):
    pos = q * (len(sorted_vals) - 1); lo = int(pos); hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _share(vals): return sum(1 for v in vals if v) / len(vals)


def _range(draw, digits):
    """The 95% range of BOOTSTRAP_N draws."""
    got = sorted(draw() for _ in range(BOOTSTRAP_N))
    return [round(_quantile(got, q), digits) for q in (0.025, 0.975)]


def _share_draw(vals, rng):
    """One resample of a yes/no share: how many of n draws hit is binomial, so no list is built."""
    n, p = len(vals), _share(vals)
    return lambda: rng.binomialvariate(n, p) / n


def _bootstrap_share(vals, seed, digits=3):
    """Seeded bootstrap 95% range for the share of true values."""
    return _range(_share_draw(vals, random.Random(seed)), digits) if vals else None


def _bootstrap_mean(vals, seed, digits=None):
    """Seeded bootstrap 95% range for the mean."""
    rng = random.Random(seed)
    return _range(lambda: sum(rng.choices(vals, k=len(vals))) / len(vals), digits) if vals else None


def _bootstrap_diff(a, b, seed, digits=3):
    """Seeded independent-bootstrap 95% range for share(a) - share(b)."""
    if not a or not b: return None
    rng = random.Random(seed); da, db = _share_draw(a, rng), _share_draw(b, rng)
    return _range(lambda: da() - db(), digits)
