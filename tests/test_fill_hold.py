import pathlib, subprocess, sys

REPO = pathlib.Path(__file__).resolve().parent.parent


def test_fill_loads_structured_holds_and_holds_only_live_repo_wide_ones(tmp_path):
    hold = lambda repo, **kw: {"repo": repo, "owner": "o", "why": "w", "until": "2999-01-01T00:00:00Z", **kw}
    code = (
        "import sys; sys.path.insert(0, 'src')\nfrom swarm.core import config as routing\n"
        "real = routing.load\n"
        f"H = {[hold('/x/whole'), hold('/x/branch', branch='lane/a'), hold('/x/old', until='2000-01-01T00:00:00Z'), 'legacy']!r}\n"
        "def load():\n"
        "    R = dict(real()); R['landing'] = {'hold': H}; return R\n"
        "routing.load = load\n"
        "from swarm import fill\n"
        "print(sorted(fill.HOLD) == sorted(['/x/whole', __import__('os').path.realpath(__import__('os').path.join(__import__('os').path.expanduser(fill.W), 'legacy'))]))\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True)
    assert r.stdout.strip() == "True", r.stdout + r.stderr
