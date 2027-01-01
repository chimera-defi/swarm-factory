"""A tidy sweep that is not due costs nothing: no disk-pressure read before the not-due gate."""
import time

from swarm.core import clean
from test_core_clean import CONF, make_clean_env


def test_not_due_tidy_reads_no_disk_pressure(tmp_path, monkeypatch):
    root, repo, e = make_clean_env(tmp_path)
    calls = []

    def counting(conf, env=None):
        calls.append(1)
        raise AssertionError("a not-due tidy must not read disk pressure")

    monkeypatch.setattr(clean, "_tidy_pressure", counting)
    assert clean.tidy({"swept": time.time() - 60}, dry=False, conf=CONF, env=e) == "not due"
    assert calls == []
    assert not (root / ".tidy.lock").exists()
