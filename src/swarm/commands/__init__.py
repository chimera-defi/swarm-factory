"""The swarm command registry: names, aliases, help, argument specs and the provider-command gates.
Command bodies stay in swarm.cli, which binds them into these rows by name (no module here imports cli)."""
import argparse
import types

from swarm.commands.options import FLAG, INT, TEMPLATE
from swarm.core import config as _config

ACTS = {"a37-watch", "add", "ask", "caps", "cancel", "costbench", "doctor", "flyrouter-guard", "fill", "fw-meter", "groom", "hamster-feed", "init", "landed-verify", "meter", "model", "nudge", "reap", "restart", "run", "send", "spawn", "tick", "tidy", "train", "tune"}

READS = {"config", "init", "search", "land-ready", "lint-brief", "sql", "ab", "stats", "fails", "study", "news", "wait", "peek", "queue", "ls", "show", "bench", "top", "trace", "regress"}

READS_TELEMETRY = {"ab", "bench", "digest", "fails", "now", "pulse", "regress", "sql", "stats", "study", "tokens", "trace"}   # unlanded asks for it only without fresh cached rows; top shows an empty picture with no telemetry

# Commands that work one provider's account: not listed, and one line instead of a run, until that provider is configured.
NEEDS = {"hamster-feed": ("tool", "hamster"), "fw-meter": ("gateway", "fireworks"), "flyrouter-guard": ("gateway", "flyrouter"), "a37-watch": ("sandbox", "agent37")}

def adopt(namespace, *modules):
    """Bind each module's top-level functions to namespace (the cli module's globals), so every cli instance and its test patches see its own state."""
    for mod in modules:
        for name, value in list(vars(mod).items()):
            if name.startswith("__") or isinstance(value, types.ModuleType): continue
            if isinstance(value, types.FunctionType) and value.__module__ == mod.__name__:
                fn = types.FunctionType(value.__code__, namespace, name, value.__defaults__, value.__closure__)
                fn.__kwdefaults__, fn.__annotations__, fn.__doc__, fn.__qualname__ = value.__kwdefaults__, value.__annotations__, value.__doc__, value.__qualname__
                namespace[name] = fn
            elif name not in namespace:
                namespace[name] = value


def bind(namespace):
    """Rows of the registry with the handler functions from namespace (a cli module's globals), one list per module instance."""
    return [(names, help, namespace[handler], args, *opts) for names, help, handler, args, *opts in _SPECS]


_SPECS = [
    ("run", "the queue runner in the foreground (what the service unit starts)", "cmd_run", ()),
    ("status", "the hourly read: queue, lanes vs caps, ok/fail 2 h, READY, STUCK; with ID: that job's row plus its rv verdict; --json: machine-readable snapshot (STATUS_NOW.json); --brief: queued/ready/stalled counts or ID state pairs; --history REGEX: matching ledger events", "cmd_status",
     ("ids*", "--json!", "--providers!", ("--all", FLAG(help="full detail; the default read is short")), ("--brief", FLAG(help="counts (queued, ready, stalled), or ID state per requested ID")),
      ("--mine", FLAG(help="my jobs only: by: matches this caller (BUS_SENDER or CRSS_SESSION); id, state, lane, age")),
      ("--history", {"help": "last ledger events whose job id matches REGEX", "default": None}), ("--limit", INT(10, help="events for --history (default 10)")))),
    ("costbench", "read provider usage and balances into provider_costs.tsv and SPEED.tsv (hourly)", "cmd_costbench", ()),
    ("pulse now", "one-screen swarm picture (alias: now); default prints the tick's status snapshot file in under 2 s; --fresh keeps the live path; --json | --lane X | --hours N", "cmd_pulse",
     ("--json!", "--lane", ("--hours", INT(24)), ("--fresh", FLAG(help="recompute the picture live instead of printing the snapshot file")))),
    ("top", "the whole swarm on one screen, stops first: the read a managing agent starts from; --json | --watch [SECONDS]", "cmd_top",
     ("--json!", ("--watch", {"nargs": "?", "type": int, "const": 60, "default": None}))),
    ("quota-pulse", "quota pulse: each lane's windows, used %%, target, next reset and meter age", "cmd_quota_pulse", ()),
    ("quota-value", "value per provider from the change in the meter between two readings and the telemetry work between them; --read reads every API lane, appends readings and asks Chrome for page-only lanes", "cmd_quota_value",
     (("--read", FLAG(help="read the usage APIs now, append dated readings and send one Chrome request for page-only lanes")),
      ("--no-send", FLAG(help="with --read, skip the Chrome request")), ("--out", {"help": "report file path (default site.priv_reports/VALUE_PER_PROVIDER.md)"}))),
    ("digest", "write DIGEST.md and PULSE.md (zero model tokens); --print outputs the digest", "cmd_digest",
     (("--print", {"dest": "print_out", "action": "store_true"}),)),
    ("tokens", "write the token and quota report (timer duty): swarm tokens --out FILE [--today D] [--days N] [--no-transcripts] [--db F]", "cmd_tokens",
     ("--db", "--out", "--today", "--days", "--no-transcripts!")),
    ("ui", "read-only web page of the queue, lanes and jobs on this machine: swarm ui [--port 8765] (http://127.0.0.1:8765)", "cmd_ui",
     ("--root", "--host", ("--port", INT(8765)))),
    ("meter", "operator meter update: swarm meter LANE reset | used=NN", "cmd_meter", ("lane", "action")),
    ("add", "validate and queue a brief", "cmd_add",
     ("file?", "--repo", "--task", "--lane", "--where", "--run", "--model", "--id", "--by", "--notify",
      ("--priority", {"type": int, "help": "priority: INT (default 5, higher first)"}),
      ("--replace", {"help": "lint FILE, cancel job ID, then queue FILE (nothing changes when the lint fails)"})),
      {"epilog": TEMPLATE, "formatter_class": argparse.RawDescriptionHelpFormatter}),
    ("spawn", "queue a brief NAME-first, same as add: spawn NAME FILE|- (or NAME --repo R --task T); existing NAME prints its state, exit 0", "cmd_spawn",
     ("name", "file?", "--repo", "--task", "--lane", "--where", "--run", "--model", "--id", "--by", "--notify", "--json!",
      ("--priority", {"type": int, "help": "priority: INT (default 5, higher first)"}),
      ("--replace", {"help": "lint FILE, cancel job ID, then queue FILE (nothing changes when the lint fails)"})),
      {"epilog": TEMPLATE, "formatter_class": argparse.RawDescriptionHelpFormatter}),
    ("lint-brief", "check a brief file before dropping it (exit 1 + reason)", "cmd_lint", ("file",)),
    ("cancel", "stop a job in any state (queued, running, on a box) and finish it without a requeue", "cmd_cancel", ("id", ("--why", {"required": True}))),
    ("drop", "move a queued brief to done/ and write a dropped STATUS row", "cmd_drop",
     ("id", ("--why", {"required": True, "help": "dup-of:<id|branch>, landed:<sha>, superseded-by:<id|branch> (or moved-to:<id>), carried-by:<id|branch> (or 'carried by <id>'), 'operator: <reason>', 'void: <reason>' or rejected:<reason>; plain words are recorded as 'operator: <reason>'"}),
     ("--branch", {"action": "append", "default": [], "metavar": "NAME", "help": "also record this branch name (any form, repeatable) in dropped.tsv"}))),
    ("reap", "drop a queued brief NAME-first, same as drop: reap NAME --why TEXT [--json]", "cmd_reap", ("name", ("--why", {"required": True}), "--json!")),
    ("land", "refresh the land-ready list; `swarm land ID --dry` shows the branch's own diff stat, without --dry it lands the reviewed branch through the merge train or says in one line why not", "cmd_land", ("id?", "--dry!", "--json!")),
    ("nudge", "tell owners about stale READY branches (site.session_cli); `swarm nudge ID TEXT` follows up a job with its submitter", "cmd_nudge", ("id?", "text*", "--json!")),
    ("train", "the landing pass (timer duty)", "cmd_train", ("--dry!",)),
    ("tune", "the lane cap pass (timer duty)", "cmd_tune", ("--dry!",)),
    ("ops", "one full maintenance pass, for real; --train or --tune runs only that part, --dry prints what it would do", "cmd_ops", ("--train!", "--tune!", "--dry!")),
    ("fill", "queue standing repo work: swarm fill [ROUND] [KIND,KIND]", "cmd_fill", ("round?", "kinds?")),
    ("land-ready", "print the branches waiting to land, one tab-separated row each", "cmd_land_ready", ("--triage!",)),
    ("sync-public", "copy main to the public mirror when it changed (timer duty)", "cmd_sync_public", ()),
    ("hamster-feed", "queue review briefs for the hamster lane (timer duty)", "cmd_hamster_feed", ()),
    ("drain", "stop new starts", "cmd_flag", ()),
    ("resume", "allow starts again", "cmd_flag", ()),
    ("caps", "show lane caps, or set them: swarm caps LANE=N ...", "cmd_caps", ("pairs*", "--no-restart!", "--json!")),
    ("model", "set a lane's model: swarm model LANE=MODEL", "cmd_model", ("pair", "--no-restart!", "--json!")),
    ("restart", "the one graceful restart after batched edits (drain: no new starts, waits for running jobs; never kills them)", "cmd_restart",
     (("--now", FLAG(help="restart at once, no drain and schedule.restart_min_gap_s does not hold it (kills running jobs; work is kept)")), "--json!")),
    ("init", "set up a new install: config from the example, the state dirs (queue, out, work), what is missing, next command", "cmd_init", ()),
    ("config", "every optional setting with its value and meaning: swarm config [WORD] filters, --check validates the file", "cmd_config",
     (("prefix", {"nargs": "?", "default": ""}), "--check!", "--json!", "--reference!")),
    ("doctor", "outside programs, found or missing (--install, --all, --dry-run); with a lane, one real call that quotes the exact error", "cmd_doctor", ("lanes*", "--json!", "--install!", "--all!", "--dry-run!")),
    ("sql", "read-only SELECT on the telemetry DB: swarm sql 'SELECT * FROM lane_day'", "cmd_sql", ("query", "--json!")),
    ("telemetry", "swarm telemetry backfill [--dry-run] | export --hours 48 [--out FILE] | rebuild-claude [--since DATE]", "cmd_telemetry",
     (("action", {"choices": ("backfill", "export", "rebuild-claude")}), "--dry-run!", ("--hours", INT(48)), "--out",
      ("--since", {"default": "2026-12-14", "help": "rebuild claude_usage rows from this UTC day"}),
      ("--root", {"help": "swarm dir to read"}), ("--db", {"help": "telemetry db to read/write"}))),
    ("ab", "on vs off for one lane lever, last 24 h: swarm ab LANE boost", "cmd_ab", ("lane", ("lever", {"help": "boost | speed | variant | model | surge"}), "--json!")),
    ("stats", "settings and their results as JSON (read-only): swarm stats [--window 7d] [--since YYYY-MM-DD] [--lane L] [--lever boost]; --merged: share of finished builds merged within 6 h, per day; --usage: command and duty step counts, slowest totals and commands never used in 30 days", "cmd_stats",
     (("--window", {"choices": ("24h", "7d", "all"), "default": "24h"}), "--since", "--lane", "--lever", "--merged!", "--usage!")),
    ("fails", "recent failures with cause, blame, detail and brief_head", "cmd_fails",
     ("--submitter", "--cause", ("--limit", INT(30)), "--json!")),
    ("bench", "daily per-lane bench and charts from the telemetry views (lane_day): swarm bench [--days 7] [--lane L] [--json] [--out DIR]", "cmd_bench",
     (("--days", INT(7)), "--lane", "--json!", ("--out", {"help": "write LANE_BENCH.md, LANE_BENCH.tsv and TOKEN_STUDY.md into DIR (the ops tick does this daily)"}))),
    ("campaign", "campaign view: swarm campaign ID [--plan | --reconcile] (briefs with campaign: ID, or an ASKS row id)", "cmd_campaign", ("id", "--plan!", "--reconcile!")),
    ("trace", "one ASKS row's telemetry trace: jobs, reviews, commit tips, landing, tokens, cost and stage times: swarm trace ASK [--json]", "cmd_trace", ("id", "--json!")),
    ("research", "persistent research track: swarm research status|init|new|relay|arms|referee|score|backoff|artifacts ...", "cmd_research",
     (("action", {"choices": ("status", "init", "new", "relay", "arms", "referee", "score", "round", "backoff", "artifacts")}), "args*",
      "--question", "--objective", "--metric", "--direction", ("--baseline", {"type": float}), "--repo", "--lane",
      ("--round", {"type": int}), "--solution-file", "--out", "--out-dir", "--ideas", "--frame", "--brief", "--receipt",
      "--outcome", "--artifact", "--arm", "--dry-run!")),
    ("drops", "dropped.tsv audit: counts then LOST rows (--all adds the rest), classed landed/replaced-landed/replaced-waiting/LOST/operator/closed; --requeue [--id ID] queues a -cont per LOST row or just that one", "cmd_drops",
     (("--days", INT(7)), "--requeue!", ("--id", {"help": "requeue only this brief id (with --requeue)"}), "--dry-run!", "--all!")),
    ("landed-verify", "audit the landed ledger against git/proof; dry-run unless --apply removes false rows and requeues their briefs", "cmd_landed_verify",
     ("--apply!", ("--root", {"help": argparse.SUPPRESS}))),
    ("study", "token-usage study and rework per UTC day plus the north star per operator-zone day (job-level tokens per landed job split work/review/rebase with n and coverage; low coverage not comparable)", "cmd_study", (("--days", INT(7)),)),
    ("feedback", "swarm feedback TEXT [--kind papercut|idea|bug] [--from NAME] | show KEY | close KEY --sha SHA | --stale-reason TEXT | repair [--apply] | no args lists open and dropped rows", "cmd_feedback",
     ("text*", ("--kind", {"choices": ("papercut", "idea", "bug"), "default": "papercut"}), ("--from", {"dest": "from_name"}), "--sha",
      ("--stale-reason", {"dest": "stale_reason"}), "--apply!")),
    ("news", "print the 10 newest SWARM_NEWS.md entries", "cmd_news", ()),
    ("notify", "watch brief prefixes for landed_notify: swarm notify add PREFIX [--to MAILBOX] | ls | rm PREFIX", "cmd_notify", (),
     {"sub": (("add", ("prefix", ("--to", {"default": _config.status_recipient()}), ("--sender", {"default": "swarm"}), "--json!")), ("ls", ("--json!",)), ("rm", ("prefix", "--json!")))}),
    ("tidy", "remove merged/finished worktrees, scratch paths and old logs", "cmd_tidy", ("--dry-run!", "--json!")),
    ("groom", "groom the queue: drop dead, dedupe, batch rb, merge fill kinds, park stale chains, bump rbb pri", "cmd_groom", ("--dry-run!",)),
    ("queue-unmerge", "undo a groom batch in queue-merged/INDEX.tsv (refuses once taken)", "cmd_queue_unmerge", ("id",)),
    ("deploy", "make main live: build and smoke-test a release, point current at it; --back undoes the last one", "cmd_deploy",
     (("sha", {"nargs": "?", "default": "main"}), "--back!", "--list!")),
    ("tick", "one housekeeping round: landing, status and the maintenance pass (run it every 30 min)", "cmd_tick", ("--json!",)),
    ("wait", "block until ID... finishes; exit 0 ok / 1 failed with the verdict line, 2 on --timeout; --on-done detaches and is woken by done_push", "cmd_wait",
     ("ids+", ("--timeout", INT(None)), "--json!", ("--on-done", {"dest": "on_done", "action": "store_true"}))),
    ("peek", "last lines of a job's output log: swarm peek ID [LINES]", "cmd_peek", ("id", ("lines", {"nargs": "?", "type": int}))),
    ("send", "send TEXT to a session: NAME job (batch jobs get a swarm add hint): swarm send ID TEXT...", "cmd_send", ("id", "text*")),
    ("queue", "queued-brief counts: swarm queue --by", "cmd_queue", ("--by!",)),
    ("unlanded", "list done-but-not-landed work (id, repo, branch, age, verdict, reason), including reviewer branches holding code; --repo NAME limits the scan", "cmd_unlanded", ("--fresh!", "--repo")),
    ("unlanded-rv", "dry run: reviewer branches with a land verdict the train would land (fix/drop never), changes nothing", "cmd_unlanded_rv", ()),
    ("ls", "jobs across queue, taken and done: swarm ls [--json]", "cmd_ls", ("--json!",)),
    ("show", "one job: state/lane/branch/age: swarm show ID", "cmd_show", ("id",)),
    ("edit", "open a queued brief in place ($EDITOR) and re-lint: swarm edit ID", "cmd_edit", ("id",)),
    ("bump", "queue priority: swarm bump ID [N] writes pri: N (higher first, ties by age)", "cmd_bump", ("id", "n?")),
    ("ask", "run one prompt read-only on the first healthy lane of a class: swarm ask [--public] [--lane scan|review|plan] [--max-lines N] [--timeout S] PROMPT_FILE", "cmd_ask",
     ("prompt_file", ("--public", FLAG(help="the prompt holds nothing private: public-only lanes may take it")),
      ("--lane", {"choices": ("scan", "review", "plan"), "default": "scan"}), ("--max-lines", INT(40)), ("--timeout", INT(60)))),
    ("search", "web search through the API in search.url: swarm search QUERY...", "cmd_search", ("query+",)),
    ("fw-meter", "timer duty: read the Fireworks plan meter", "cmd_fw_meter", ("--root",)),
    ("flyrouter-guard", "timer duty: on any FlyRouter charge turn that lane off and tell the operator", "cmd_flyrouter_guard", ()),
    ("a37-watch", "timer duty: log Agent37 balance, boxes and job counts, then run the care checks", "cmd_a37_watch", ()),
    ("regress", "regression alarms: each metric now/baseline/verdict against its 7-day baseline; --json machine-readable", "cmd_regress", ("--json!",)),
]
