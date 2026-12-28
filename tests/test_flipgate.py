import json

from swarm.addons import flipgate


def rows(old, new, **extra):
    return [{"id": i, "old": o, "new": n, **extra} for i, (o, n) in enumerate(zip(old, new))]


def test_wake_counts_breaks_against_fixes():
    assert flipgate.wake(rows([0, 0, 1, 1], [1, 1, 0, 1]))["keep"]
    assert not flipgate.wake(rows([0, 1], [1, 0]))["keep"]
    assert not flipgate.wake(rows([0], [1], applied=False))["keep"]


def test_sleep_tolerates_only_rerun_noise_per_source():
    assert flipgate.margin(100, 0.09) == 3
    lossy = rows([1] * 4 + [0] * 96, [0] * 4 + [1] * 8 + [0] * 88, source="a")
    assert flipgate.sleep(lossy, 0.09)["keep"]
    hidden = rows([1] * 4, [0] * 4, source="b") + rows([0] * 9, [1] * 9, source="c")
    out = flipgate.sleep(hidden, 0.09)
    assert out["net"] == 5 and not out["keep"]
    same = rows([1, 0], [1, 0])
    assert not flipgate.sleep(same, 0.09)["keep"]
    assert flipgate.sleep(same, 0.09, tokens_old=10, tokens_new=9)["keep"]


def test_cli_exit_codes(tmp_path, capsys):
    f = tmp_path / "p.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows([0, 1], [1, 1])))
    assert flipgate.main(["wake", str(f)]) == 0
    assert flipgate.main(["rho", str(f)]) == 0
    f.write_text('{"id": 1, "old": 2, "new": 0}\n')
    assert flipgate.main(["wake", str(f)]) == 2
