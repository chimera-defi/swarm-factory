"""The content of every diagram. PAGES maps a file name to a function returning (width, html)."""

_PATHS = {
    "you": '<circle cx="12" cy="8" r="4"/><path d="M4 21c1-5 4-7 8-7s7 2 8 7"/>',
    "agent": '<rect x="4" y="8" width="16" height="11" rx="3"/><path d="M12 8V4M9 13v1M15 13v1"/>',
    "file": '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4M9 12h6M9 16h6"/>',
    "queue": '<rect x="4" y="4" width="16" height="4" rx="1.5"/><rect x="4" y="10" width="16" height="4" rx="1.5"/><rect x="4" y="16" width="16" height="4" rx="1.5"/>',
    "lanes": '<path d="M4 6h16M4 12h16M4 18h16"/><circle cx="9" cy="6" r="2"/><circle cx="15" cy="12" r="2"/><circle cx="7" cy="18" r="2"/>',
    "host": '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
    "server": '<rect x="4" y="3" width="16" height="8" rx="2"/><rect x="4" y="13" width="16" height="8" rx="2"/><path d="M8 7h.01M8 17h.01"/>',
    "cloud": '<path d="M7 18h10a4 4 0 0 0 .5-8 6 6 0 0 0-11.6 1.3A3.4 3.4 0 0 0 7 18z"/>',
    "review": '<circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5M8.5 11l2 2 3.5-4"/>',
    "test": '<path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3M8 15h8"/>',
    "merge": '<circle cx="6" cy="5" r="2.5"/><circle cx="6" cy="19" r="2.5"/><circle cx="18" cy="14" r="2.5"/><path d="M6 7.5v9M6 8c0 5 5 6 9.500 6"/>',
    "branch": '<circle cx="6" cy="5" r="2.5"/><circle cx="6" cy="19" r="2.5"/><circle cx="18" cy="7" r="2.5"/><path d="M6 7.500v9M18 9.500c0 4-5 4-11 7"/>',
    "gear": '<circle cx="12" cy="12" r="3.500"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.600 5.600l2 2M16.400 16.400l2 2M5.600 18.400l2-2M16.400 7.600l2-2"/>',
    "check": '<circle cx="12" cy="12" r="8.500"/><path d="M8 12.500l2.500 2.500L16 9.500"/>',
}
ICONS = '<svg width="0" height="0" style="position:absolute">' + "".join(
    f'<symbol id="{k}" viewBox="0 0 24 24">{v}</symbol>' for k, v in _PATHS.items()) + "</svg>"


def icon(name):
    return f'<svg class="i"><use href="#{name}"/></svg>'


def card(name, title, text="", kind="", tags=()):
    sub = f"<span>{text}</span>" if text else ""
    chips = "".join(f'<i class="tag" style="font-style:normal">{t}</i>' for t in tags)
    return f'<div class="card {kind}">{icon(name)}<div><b>{title}</b>{sub}{chips}</div></div>'


def down(label="", spine=False):
    note = f"<em>{label}</em>" if label else ""
    return f'<div class="down{" spine" if spine else ""}">{note}</div>'


def step(main, head="", text="", kind="plain"):
    """A card on the spine, with an optional way out to the right."""
    out = f'<div class="side"></div><div class="exit {kind}"><small>{head}</small>{text}</div>' if head else ""
    return f'<div class="row">{main}{out}</div>'


def mini(name, title, text):
    return f'<div class="mini">{icon(name)}<b>{title}</b><span>{text}</span></div>'


def banner():
    boxes = "".join(
        f'<rect x="{x}" y="{y}" width="92" height="44" rx="10" fill="var(--card)" stroke="var(--line)" stroke-width="2"/>'
        f'<path d="M{x + 16} {y + 17}h60M{x + 16} {y + 29}h38" stroke="var(--muted)" stroke-width="4" stroke-linecap="round"/>'
        for x, y in ((0, 40), (14, 108), (0, 176)))
    lanes = "".join(
        f'<path d="M92 {a}H112C150 {a} 150 {b} 188 {b}H292C330 {b} 330 130 362 130" fill="none" stroke="var(--line)" stroke-width="3"/>'
        f'<rect x="214" y="{b - 17}" width="52" height="34" rx="9" fill="var(--soft)" stroke="var(--accent)" stroke-width="2.500"/>'
        for a, b in ((62, 62), (130, 130), (198, 198)))
    motif = (f'<svg width="430" height="260" viewBox="-3 0 430 260" style="position:absolute;right:32px;top:30px">{lanes}{boxes}'
             '<circle cx="388" cy="130" r="34" fill="var(--oksoft)" stroke="var(--ok)" stroke-width="3"/>'
             '<path d="M373 131l11 11 20-23" fill="none" stroke="var(--ok)" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/></svg>')
    text = ('<div style="position:absolute;left:56px;top:40px;width:760px">'
            '<div style="font-size:92px;font-weight:800;letter-spacing:-2px;line-height:1.1">Swarm Factory</div>'
            '<div style="width:96px;height:8px;border-radius:4px;background:var(--accent);margin:12px 0 16px"></div>'
            '<div style="font-size:44px;line-height:1.3;color:var(--muted)">Your agents hand it work.<br>It runs, reviews and merges it.</div></div>')
    return 1280, f'<div style="position:relative;height:292px">{text}{motif}</div>'


def overview():
    where = ('<div class="group"><h3>Where it runs</h3><div class="three">'
             + mini("host", "This machine", "the default") + mini("gear", "Local container", "Docker or Podman")
             + mini("server", "Your server", "over SSH, optional") + mini("cloud", "Cloud box", "Agent37 or Devin")
             + mini("agent", "Hamster", "model and sandbox") + mini("file", "Your provider", "provider_dir")
             + "</div></div>")
    return 440, "".join([
        card("agent", "You or your agent", "has work to hand off", "accent"), down(),
        card("file", "Brief files", "one short text file per job"), down("swarm add"),
        card("queue", "Queue", "jobs wait for a free slot"), down(),
        card("lanes", "Lanes", "each is a coding tool plus a model plan, working on its own git branch"), down(),
        where, down(),
        card("review", "Review by a model", "verdict: land, fix or drop"), down(),
        card("test", "Tests", "the branch is rebased, then tested"),
        '<div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">',
        "<div>" + down("if all pass") + card("merge", "Merged into local main", "only in repos you allow", "ok") + "</div>",
        "<div>" + down("if not") + card("branch", "Branch kept for you", "drop, failed test or repo not allowed", "warn") + "</div>",
        "</div>",
    ])


def agent_flow():
    jobs = ('<div class="group"><h3>Swarm runs many jobs in parallel</h3><div class="three">'
            + "".join(mini("gear", f"Job {n}", "own branch") for n in (1, 2, 3)) + "</div></div>")
    return 440, "".join([
        card("you", "You", "talk to your agent"), down(),
        card("agent", "Your agent", "writes a brief for each job", "accent"), down("swarm add"),
        card("agent", "Your agent keeps working", "it does not wait for the jobs", "accent"), down("meanwhile"),
        jobs, down(),
        card("merge", "swarm train", "reviewed, tested branches are merged", "ok"), down("swarm status"),
        card("agent", "Your agent reads the results", "what merged, what needs a look", "accent"), down(),
        card("you", "You get the report"),
    ])


def where_jobs_run():
    return 460, "".join([
        step(card("queue", "A job is ready to start")), down(spine=True),
        step(card("file", "Must it stay here?", "it says where: host, or needs files only this machine has"),
             "yes", "Runs on this machine", "ok"), down("no", spine=True),
        step(card("gear", "Reason to move it?", "high load, 5 jobs already here, a heavy job, or a free slot on your server"),
             "no", "Runs on this machine", "ok"), down("yes", spine=True),
        step(card("server", "Your own server, over SSH", "if a slot is free", "accent"),
             "never sent here", "Private-marked briefs and denied repos"), down("otherwise", spine=True),
        step(card("cloud", "On-demand cloud box", "Agent37 or Devin, created when needed", "accent"),
             "no box free", "Runs on this machine", "ok"),
        '<div class="note">The setting sandbox.provider can name local containers or your own provider '
        'instead. A Hamster lane can build in Hamster&#39;s own sandbox. Boxes are optional; only some lanes can use one.</div>',
    ])


def life_of_brief():
    return 460, "".join([
        step(card("file", "swarm add", "checks the brief")), down(spine=True),
        step(card("queue", "queue/", "waits here")), down(spine=True),
        step(card("lanes", "Lane free?", "the runner looks for one"), "no", "Stays in the queue"), down("yes", spine=True),
        step(card("branch", "taken/", "plus a git worktree on branch lane/ID-swarm")), down(spine=True),
        '<div class="row" style="align-items:stretch">' + card("gear", "A coding tool works", "on the task", "accent") + '<div class="side" style="align-self:center"></div>'
        '<div class="stack"><div class="exit bad"><small>failed</small>A row in STATUS.tsv</div>'
        '<div class="exit warn"><small>time limit or restart</small>Work is saved and queued again as ID&#8209;cont. '
        'After too many attempts: STUCK.md</div></div></div>', down("ok", spine=True),
        card("check", "OK, with a code change"), down(),
        card("review", "Review brief rv-ID is queued", "another model run"), down(),
        card("file", "VERDICT: land, fix or drop"), down(),
        card("merge", "Landing pass", "see below", "ok"),
    ])


def landing_pass():
    return 460, "".join([
        step(card("branch", "Finished branches")), down(spine=True),
        step(card("branch", "Rebase onto main", "in a separate worktree"), "conflict", "One resolver brief is queued, else parked", "warn"), down(spine=True),
        step(card("check", "Gates", "has the commits, changes something, does not undo main"), "refused", "Branch kept, main untouched", "bad"), down(spine=True),
        step(card("test", "Tests pass?"), "no", "Branch kept, main untouched", "bad"), down("yes", spine=True),
        step(card("review", "Approved?"), "no", "Tested, awaiting review", "warn"), down("yes", spine=True),
        step(card("file", "Repo in landing.auto?"), "no", "Tested, ready for owner PR", "warn"), down("yes", spine=True),
        step(card("merge", "Merge", "git merge --no-ff into local main", "ok")),
    ])


def modules():
    def box(x, y, w, title, text):
        return (f'<div class="card" style="position:absolute;left:{x}px;top:{y}px;width:{w}px;height:104px;display:block;text-align:center">'
                f"<b>{title}</b><span>{text}</span></div>")
    arrows = ["M70 74V152", "M370 74V152", "M188 74V318", "M252 74V318",
              "M70 256V318", "M390 256V318", "M300 256L130 318"]
    svg = ('<svg width="440" height="440" style="position:absolute;left:0;top:0" fill="none" stroke="var(--muted)" stroke-width="2">'
           '<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="11" markerHeight="11" markerUnits="userSpaceOnUse" orient="auto-start-reverse">'
           '<path d="M0 0L10 5L0 10z" fill="var(--muted)" stroke="none"/></marker></defs>'
           + "".join(f'<path d="{d}" marker-end="url(#a)"/>' for d in arrows)
           + '<path d="M200 374H240" marker-start="url(#a)" marker-end="url(#a)"/></svg>')
    return 468, ('<div style="position:relative;height:426px;width:440px">' + svg
                 + '<div class="card accent" style="position:absolute;left:0;top:0;width:440px;height:74px;display:block;text-align:center">'
                   "<b>entry scripts and cli</b><span>wire the modules together</span></div>"
                 + box(0, 152, 175, "adapters", "coding tools, usage and quota")
                 + box(265, 152, 175, "addons", "reports, feedback, views")
                 + box(0, 318, 200, "core", "queue, runner, reviews, landing")
                 + box(240, 318, 200, "boxes", "local and remote sandboxes")
                 + "</div>")


def architecture():
    def group(title, cards):
        return f'<div class="group"><h3>{title}</h3>{"".join(cards)}</div>'
    db = ("task DB",)
    return 440, "".join([
        card("gear", "app.py", "composition root: wires the three groups below", "accent"), down(),
        group("src/swarm/core/ (no add-on imports)", [
            card("file", "paths.py, secrets.py", "bottom layer"),
            card("check", "config.py", "validated schema"),
            card("file", "brief.py, history.py, receipt.py, causes.py", "briefs and job state"),
            card("server", "task.py, telemetry.py", "one SQLite WAL database: the task DB"),
            card("lanes", "rules.py, allocator.py", "lane slots and concurrency clamp", tags=db),
            card("merge", "landing/: state.py, review.py, train.py", "async, non-blocking", tags=db),
            card("queue", "notify.py, scheduler.py", "sweep line and insights", tags=("task DB", "paths")),
        ]), '<div style="height:12px"></div>',
        group("Plug-in box providers", [
            card("cloud", "boxes/", "providers: docker, ssh, agent37, devin, your own; also hamster", tags=("paths",))]),
        '<div style="height:12px"></div>',
        group("src/swarm/addons/", [
            card("review", "reports.py, views.py", "read-only SQLite views and read verbs", tags=db),
            card("you", "operator and feedback duties, media", "optional")]),
        '<div class="note">A tag such as <i class="tag" style="font-style:normal">task DB</i> marks what a module uses.</div>',
    ])


PAGES = {
    "banner": banner,
    "overview": overview,
    "agent-flow": agent_flow,
    "where-jobs-run": where_jobs_run,
    "life-of-brief": life_of_brief,
    "modules": modules,
    "landing-pass": landing_pass,
    "architecture": architecture,
}
