"""Box and provider timer verbs: a37-watch, fw-meter, flyrouter-guard and hamster-feed."""

def cmd_fw_meter(a):
    sys.exit(probe.fw_meter(["--root", a.root] if a.root else []))


def cmd_flyrouter_guard(_): sys.exit(probe.flyrouter_guard())


def cmd_a37_watch(a):
    offload.a37_watch()


def cmd_hamster_feed(a):
    """Queue review briefs for the hamster lane (timer duty)."""
    hamster_feed(ROOT)


def hamster_feed(root=None):
    return _feedback.hamster_feed() if root is None else _feedback.hamster_feed(root)
