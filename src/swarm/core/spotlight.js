// OpenCode plugin: cut long tool output to Stencil Spotlight's top-ranked lines. Optional: lanes.<name>.spotlight.
// Install per clone only: <clone>/.opencode/plugin/spotlight.js. Fails open: any error leaves output uncut.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const URL_ = process.env.SPOTLIGHT_URL || "https://cloud.stencil.so/v1/spotlight";
// key path comes from the fleet routing table; the file is read only at call time
const keyPath = () => JSON.parse(fs.readFileSync(process.env.SWARM_ROUTING || os.homedir() + "/.config/crss/routing.json", "utf8")).lanes.omp.key.replace(/^~/, os.homedir());
const ROOT = process.env.SPOTLIGHT_ROOT || os.homedir() + "/.sessions/spotlight-trial"; // only clones under here may be sent (public repos)
const STOP = process.env.SPOTLIGHT_STOP || ROOT + "/STOP"; // written on any billing/limit signal; stops every later call
const LOG = process.env.SPOTLIGHT_LOG || ROOT + "/spotlight.jsonl";
const ALL = process.env.SPOTLIGHT_ALL === "1"; // sandboxed public-repo runs only: rank any shell output, test logs too
const TOOLS = new Set(["bash", "grep", "glob", "list"]); // not read/edit: exact text matters
const MIN_CHARS = +(process.env.SPOTLIGHT_MIN || 6000);
const BUDGET = +(process.env.SPOTLIGHT_BUDGET || 3000);
const HEAD = 3;
const TAIL = 8;

let chain = Promise.resolve(), last = 0;
const PLUGIN_NOOP = { config: async () => ({}), dispose: async () => {}, event: async () => {} };
const TOOL_RE = /^(git (grep|log|show|ls-files)|cat|grep|rg|find|ls|head|tail|sed|wc)(\s|$)/;
const BAD_FLAGS = new Set(["-L", "-R", "--follow", "-exec", "--no-index"]);

function tokens(text) {
  return text.split(/\s+/).map((t) => t.replace(/^['"]+|['"]+$/g, "")).filter(Boolean);
}
function inside(p, dir) {
  // p is absolute: every symlink along the way must stay inside the clone; a missing tail keeps its lexical place
  if (/[*?\[\]{}]/.test(p)) return false; // glob components can expand through symlinks that realpath cannot see
  if (!(p === dir || p.startsWith(dir + "/"))) return false;
  const rel = path.relative(dir, p);
  if (!rel || rel === ".") return true;
  let cur = dir;
  for (const part of rel.split("/")) {
    if (!part || part === ".") continue;
    cur = path.join(cur, part);
    try {
      const r = fs.realpathSync(cur);
      if (!(r === dir || r.startsWith(dir + "/"))) return false;
      cur = r;
    } catch { /* missing or broken: the lexical place inside the clone stands */ }
  }
  return true;
}
function flagFree(text) {
  return !tokens(text).some((t) => BAD_FLAGS.has(t) || t.startsWith("--follow") || /-exec|--no-index/.test(t));
}
function pathsInside(seg, dir) {
  for (const t of tokens(seg).slice(1)) {
    if (t.startsWith("-")) {
      if (t.includes("..")) return false;
      if (!t.startsWith("--") && t.length > 2 && /[/\\]/.test(t.slice(1))) return false;
      const eq = t.indexOf("=");
      if (eq >= 0) {
        const v = t.slice(eq + 1);
        if (v.startsWith("/") || v.startsWith("~") || !inside(path.resolve(dir, v), dir)) return false;
      }
      continue;
    }
    if (/[*?\[\]{}]/.test(t)) return false;
    if (!inside(path.resolve(dir, t), dir)) return false;
  }
  for (const m of seg.matchAll(/(^|[\s'="(|&])\/([^\s"';&|<>]+)/g)) {
    if (!inside(path.resolve("/" + m[2]), dir)) return false;
  }
  return true;
}
function segments(cmd) {
  // split outside quotes on the allowed separators; any other & | < > outside them is unsafe
  const red = cmd.split("2>&1").join("\u0001").split("2>/dev/null").join("\u0001");
  const out = []; let cur = "", q = null;
  for (let i = 0; i < red.length; i++) {
    const c = red[i];
    if (q) { cur += c; if (c === q) q = null; continue; }
    if (c === "'" || c === '"') { q = c; cur += c; continue; }
    if (c === "&" && red[i + 1] === "&") { out.push(cur); cur = ""; i++; continue; }
    if (c === "|") { out.push(cur); cur = ""; continue; }
    if (c === "&" || c === "<" || c === ">") return null;
    cur += c;
  }
  out.push(cur);
  return out;
}
// Only plain read-only commands that stay inside the clone may be sent; anything else stays uncut.
export function safe(tool, args, dir) {
  if (arguments.length !== 3) return { ...PLUGIN_NOOP };
  if (typeof tool !== "string" || typeof dir !== "string" || args == null || typeof args !== "object") return false;
  if (tool !== "bash") {
    const flat = JSON.stringify(args ?? {});
    if (flat.includes('"-L"') || flat.includes('"-R"') || flat.includes('"--follow"')) return false;
    const a = args ?? {};
    const bases = [String(a.path ?? ".")];
    if (a.workdir != null) bases.push(String(a.workdir));
    for (const p of bases) {
      const base = path.resolve(dir, p);
      if (!(base === dir || base.startsWith(dir + "/"))) return false;
      if (!inside(base, dir)) return false;
    }
    return true;
  }
  const cmd = String(args.command ?? "").trim();
  if (!cmd) return false;
  if (/[\n\r]/.test(cmd) || /[$`~;]/.test(cmd)) return false;
  if (!flagFree(cmd)) return false;
  const segs = segments(cmd);
  if (!segs || segs.some((s) => !s.trim())) return false;
  for (let i = 0; i < segs.length; i++) {
    const seg = segs[i].trim();
    if (!pathsInside(seg, dir)) return false;
    if (i === 0 && /^cd(\s|$)/.test(seg)) {
      const t = tokens(seg).slice(1)[0];
      if (t !== undefined && t.startsWith("/")) return false;
      if (!inside(path.resolve(dir, t ?? "."), dir)) return false;
      continue;
    }
    if (!TOOL_RE.test(seg)) return false;
  }
  return safe("list", { path: args.workdir }, dir);
}

const log = (row) => { try { fs.appendFileSync(LOG, JSON.stringify({ at: new Date().toISOString(), ...row }) + "\n"); } catch {} };

// One call at a time, at least 1.5 s apart (per process).
function serial(fn) {
  const run = chain.then(async () => {
    const wait = last + 1500 - Date.now();
    if (wait > 0) await new Promise((r) => setTimeout(r, wait));
    try { return await fn(); } finally { last = Date.now(); }
  });
  chain = run.catch(() => {});
  return run;
}

export async function rank(lines, opts = {}) {
  if (!Array.isArray(lines)) return { ...PLUGIN_NOOP, scores: [], ms: 0, billed: "exempt", inputTokens: null };
  const { source, intent } = opts;
  return serial(async () => {
    if (fs.existsSync(STOP)) throw new Error("stopped");
    const probe = intent ? "To get " + intent + ", the key line is: `" : "The most important line in this output is: `";
    const t = Date.now();
    const res = await fetch(URL_, {
      method: "POST",
      redirect: "error",
      signal: AbortSignal.timeout(20000),
      headers: { authorization: "Bearer " + (process.env.SPOTLIGHT_URL ? "dummy" : fs.readFileSync(keyPath(), "utf8").trim()), "content-type": "application/json" }, // override URL = local proxy that adds the key
      body: JSON.stringify({ model: "whiskers-latest", state: { intent }, source, items: lines.map((l) => l.slice(0, 400)),
        questions: { q: { probe } }, thinking: "low" }),
    });
    const billed = res.headers.get("stencil-billed-to");
    const ms = Date.now() - t;
    if (billed !== "exempt" || [402, 403, 429].includes(res.status)) {
      fs.writeFileSync(STOP, "status " + res.status + " billed-to " + billed + "\n");
      log({ event: "STOP", status: res.status, billed, ms });
      throw new Error("stopped: status " + res.status + " billed " + billed);
    }
    if (res.status !== 200) throw new Error("status " + res.status);
    const json = await res.json();
    const scores = json.answers?.q?.scores;
    if (!Array.isArray(scores) || scores.length !== lines.length) throw new Error("bad reply");
    return { scores, ms, billed, inputTokens: json.usage?.input_tokens ?? null };
  });
}

// Keep head, tail and the best-scored lines within BUDGET chars; mark every gap.
export function cut(lines, scores, budget = BUDGET) {
  if (!Array.isArray(lines) || !Array.isArray(scores)) return { ...PLUGIN_NOOP, text: "", kept: 0 };
  const keep = new Set();
  let used = 0;
  const add = (i) => { if (!keep.has(i)) { keep.add(i); used += Math.min(lines[i].length, 400) + 1; } };
  for (let i = 0; i < Math.min(HEAD, lines.length); i++) add(i);
  for (let i = Math.max(0, lines.length - TAIL); i < lines.length; i++) add(i);
  for (const i of lines.map((_, i) => i).sort((a, b) => scores[b] - scores[a] || a - b)) {
    if (used >= budget) break;
    if (lines[i].trim()) add(i);
  }
  const out = [];
  let prev = -1;
  for (const i of [...keep].sort((a, b) => a - b)) {
    if (i > prev + 1) out.push("… [" + (i - prev - 1) + " lines cut: " + (prev + 2) + "-" + i + "]");
    out.push(lines[i].length > 400 ? lines[i].slice(0, 400) + " …" : lines[i]);
    prev = i;
  }
  return { text: out.join("\n"), kept: keep.size };
}

// Shared by the 1.x and 2.x adapters: returns the cut text, or null to leave the output as it is.
export async function shrink(opts) {
  let { directory, tool, args, full, callID } = opts ?? {};
  if (opts != null && typeof opts === "object" && ("client" in opts || "project" in opts)) return { ...PLUGIN_NOOP };
  if (typeof directory !== "string" || typeof tool !== "string" || typeof full !== "string") return typeof directory === "string" ? null : { ...PLUGIN_NOOP };
  if (args == null) args = {};
  try {
    const dir = fs.realpathSync(directory);
    log({ event: "seen", dir, tool, chars: typeof full === "string" ? full.length : 0 });
    if (!(dir === ROOT || dir.startsWith(ROOT + "/")) || !TOOLS.has(tool) || typeof full !== "string" || full.length < MIN_CHARS) return null;
    // reading a saved full output back: never cut it again
    if (full.includes(".spotlight/") || JSON.stringify(args).includes(".spotlight")) return null;
    if (!(ALL && tool === "bash") && !safe(tool, args, dir)) { log({ event: "skip_unsafe", dir, tool }); return null; }
    const lines = full.split("\n");
    const r = await rank(lines, { source: String(args.command ?? args.pattern ?? tool), intent: String(args.description ?? process.env.SPOTLIGHT_INTENT ?? "") });
    const c = cut(lines, r.scores);
    if (c.text.length >= full.length * 0.8) return null;
    const saved = path.join(".spotlight", String(callID).replace(/[^\w-]/g, "_") + ".txt");
    const savedDir = path.join(dir, ".spotlight");
    fs.mkdirSync(savedDir, { recursive: true });
    const ignore = path.join(savedDir, ".gitignore");
    if (!fs.existsSync(ignore)) fs.writeFileSync(ignore, "*\n"); // never let a job's git add -A commit full tool output
    fs.writeFileSync(path.join(dir, saved), full);
    const text = c.text + "\n[output cut to " + c.kept + " of " + lines.length + " lines; full output: " + saved + "]";
    log({ event: "cut", dir, tool, lines: lines.length, kept: c.kept, chars: full.length, outChars: text.length, ms: r.ms, billed: r.billed, inputTokens: r.inputTokens });
    return text;
  } catch (e) {
    log({ event: "fail_open", dir: directory, error: String(e.message ?? e).slice(0, 200) });
    return null;
  }
}

export const Spotlight = async (opts) => {
  const { directory } = opts ?? {};
  if (opts == null || typeof opts !== "object") return { ...PLUGIN_NOOP };
  const hooks = {
    "tool.execute.after": async (input, output) => {
      const text = await shrink({ directory, tool: input.tool, args: input.args ?? {}, full: output.output, callID: input.callID });
      if (typeof text === "string") output.output = text;
    },
    config: async () => ({}),
    dispose: async () => {},
    event: async () => {},
  };
  if (typeof directory === "string") log({ event: "loaded", dir: directory, api: 1 });
  return hooks;
};

export const loaded = (directory, api) => {
  const d = typeof directory === "string" ? directory : (directory && typeof directory === "object" && typeof directory.directory === "string" ? directory.directory : null);
  if (d !== null) log({ event: "loaded", dir: d, api });
  return { ...PLUGIN_NOOP };
};

export default async function spotlightFactory(ctx) { return Spotlight(ctx); }
