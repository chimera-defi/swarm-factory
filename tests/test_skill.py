"""skills/swarm/SKILL.md stays short and names only commands that exist."""
import re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_skill_commands_exist_and_it_stays_short():
    text = (ROOT / "skills/swarm/SKILL.md").read_text()
    help_ = subprocess.run([sys.executable, str(ROOT / "swarm"), "--help"], capture_output=True, text=True, check=True).stdout
    known = set(re.search(r"\{([\w,-]+)\}", help_)[1].split(","))
    used = set(re.findall(r"`swarm ([a-z-]+)", text))
    assert used and used <= known, used - known
    assert len(text.splitlines()) < 80
