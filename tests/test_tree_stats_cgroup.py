import os

import pytest

from swarm.core import jobproc, worker


def _fake_cgroup(tmp_path, memory_stat, cpu_stat):
    (tmp_path / "memory.stat").write_text(memory_stat)
    (tmp_path / "cpu.stat").write_text(cpu_stat)
    return tmp_path


def test_cgroup_stats_reads_anon_and_cpu(tmp_path):
    cg = _fake_cgroup(
        tmp_path,
        "anon 10485760\nfile 999999999\nkernel 1234\n",
        "usage_usec 2500000\nuser_usec 1\n",
    )
    mem_kb, cpu_s = worker.cgroup_stats(cg)
    assert mem_kb == 10240
    assert cpu_s == 2.5


def test_cgroup_stats_requires_counters(tmp_path):
    cg = _fake_cgroup(tmp_path, "file 999\n", "usage_usec 1\n")
    with pytest.raises(ValueError):
        worker.cgroup_stats(cg)


def test_tree_stats_uses_cgroup_when_given(tmp_path):
    cg = _fake_cgroup(tmp_path, "anon 2048\nfile 4096\n", "usage_usec 300000\n")
    assert worker.tree_stats(os.getpid(), cgroup=cg) == (2, 0.3)


def test_tree_stats_falls_back_to_proc(monkeypatch):
    monkeypatch.setattr(jobproc, "cgroup_dir", lambda pid: None)
    rss, cpu = worker.tree_stats(os.getpid())
    assert rss > 0
    assert cpu > 0
