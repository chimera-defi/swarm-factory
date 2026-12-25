"""Flat modules forward patches to the package code that moved out of them."""
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path: sys.path.insert(0, _p)

from swarm.core import telemetry
from swarm.core import telemetry_parse


@pytest.mark.parametrize("flat, owner, name", [(telemetry, telemetry_parse, "ROOT"), (telemetry, telemetry_parse, "time")])
def test_patch_reaches_owner_and_is_undone(flat, owner, name):
    real, fake = getattr(owner, name), object()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(flat, name, fake)
        assert getattr(owner, name) is fake and getattr(flat, name) is fake
    assert getattr(owner, name) is real and getattr(flat, name) is real
