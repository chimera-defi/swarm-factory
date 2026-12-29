"""The tick's telemetry and PULSE refreshes run before the slow grooming/landing/tidy/drops steps."""
def test_refresh_duties_run_before_the_slow_steps(configure):
    from swarm import ops_loop
    configure({"ops.addons": ["operator", "feedback"]})
    names = [d.__name__ for d in ops_loop.duties()]
    for fast in ("telemetry_tick", "pulse_snapshot", "digest"):
        assert fast in names, (fast, names)
    for fast in ("telemetry_tick", "pulse_snapshot", "digest"):
        for slow in ("groom_unreviewed", "landing", "tidy", "drops_neverland"):
            assert names.index(fast) < names.index(slow), (fast, slow, names)

def test_the_fast_pulse_refreshes_do_not_wait_for_telemetry_tick(configure):
    from swarm import ops_loop
    configure({"ops.addons": ["operator", "feedback"]})
    names = [d.__name__ for d in ops_loop.duties()]
    for fast in ("status_snap", "pulse_snapshot"):
        assert names.index(fast) < names.index("telemetry_tick"), (fast, names)
    assert names.index("status_snap") < names.index("pulse_snapshot"), names
