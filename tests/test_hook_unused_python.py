import pathlib, sys
REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from swarm.hooks import unused_python as h


def test_unused_added_and_leftover():
    added = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,3 @@\n+import os, json\n+x = json.dumps({})\n"
    assert "os" in h.check(added, "")
    helper = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,4 @@\n+def dead():\n+    return 1\n+x = 2\n"
    assert "dead" in h.check(helper, "")
    leftover = "--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,2 @@\n import os\n-x = os.sep\n y = 1\n"
    assert "os" in h.check(leftover, "")
    clean = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,3 @@\n+import os\n+x = os.sep\n"
    assert h.check(clean, "") is None
