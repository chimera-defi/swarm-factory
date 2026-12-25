"""Every OpenCode run carries its own title: no extra model call, and none to a paid default model."""
from conftest import lane
from swarm.boxes import agent37 as sandbox_a37


def test_a_run_names_itself():
    for variant in (None, "low"):
        args = sandbox_a37.opencode_args("opencode/x-free", variant)
        assert args[args.index("--title") + 1] and args[args.index("-m") + 1] == "opencode/x-free"


def test_devin_model_header_and_fallback(swarm_stack, fake_bin, tmp_path):
    fake_bin.add("devin", 'echo "ARGS $@"')
    fake_bin.add("systemd-run",
                 'while [ $# -gt 0 ]; do\n'
                 '  case "$1" in\n'
                 '    --user|--scope|-q|--quiet) shift;;\n'
                 '    --unit|-p) shift 2;;\n'
                 '    --) shift; break;;\n'
                 '    -*) shift;;\n'
                 '    *) break;;\n'
                 '  esac\n'
                 'done\n'
                 'while [ "$(basename "$1")" = nice ] || [ "$(basename "$1")" = ionice ]; do\n'
                 '  shift; while [ $# -gt 0 ] && [ "${1#-}" != "$1" ]; do [ "$1" = "-n" ] && shift 2 || shift; done\n'
                 'done\n'
                 'exec "$@"')
    fake_bin.add("ionice", 'exec "$@"')
    st = swarm_stack({"devin": lane(tool="devin", model="swe-2-1", light_model="swe-2-1", gateway="devin", cap=1,
                                    trailer_by_model={"swe-2-1": "Devin", "swe-2-1-max": "Devin Max"})})
    r = st.load("run")
    for m, want in (("swe-2-1-max", "swe-2-1-max"), ("evil; rm", r.R["lanes"]["devin"]["model"]), ("", r.R["lanes"]["devin"]["model"])):
        task = {"id": "tm", "cwd": str(tmp_path), "brief": "x\n", "opts": {"model": m} if m else {}}
        r.run("devin", task)
        assert f"--model {want} " in (st.root / "out" / "tm.devin.log").read_text(), (m, (st.root / "out" / "tm.devin.log").read_text())
    assert r.used_model("devin", {"opts": {"model": "swe-2-1"}})[0] == "swe-2-1"
    assert r.used_model("devin", {"opts": {}})[0] == r.R["lanes"]["devin"]["model"]
