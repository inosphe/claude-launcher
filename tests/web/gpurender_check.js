/* The terminals draw on a WebGL canvas, not in DOM rows (claunch-i9oms).

   xterm's DOM renderer rewrites a row's spans for every line of output, and
   every rewrite is a mutation each observing content script walks the
   document for. A profile of a busy session's tab had a password manager's
   MutationObserver scanning for 5.2 s of 12 s, with typing queued behind it.
   On the WebGL renderer the output mutates nothing.

   Pinned here:
     - attachGpuRenderer (sliced from the shipped app.js) loads the addon,
       disposes it when the context is lost, and leaves the terminal on the
       DOM renderer -- without throwing -- where the addon is missing or
       refuses to load;
     - the session terminal and the CLI terminal both get it, after open();
     - index.html loads the vendored addon after xterm and before app.js,
       and the vendored file is the UMD build that defines WebglAddon.

   claunch-k2ewx.1 adds a second subject: the reading itself. The render
   meter says how expensive this tab is, and cannot say which renderer is
   paying -- WebGL, or DOM rows because the browser refused the addon, or
   DOM rows because the context was taken back after it worked. Pinned
   here: attachGpuRenderer reports the right one of those three to the
   registry, and the registry words them apart and asks the meter to
   repaint when the reading changes. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function sliceFunction(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate function ${name}`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth += 1;
    else if (src[j] === "}") { depth -= 1; if (depth === 0) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced function ${name}`);
}

function run(globals) {
  const ctx = { ...globals };
  vm.createContext(ctx);
  vm.runInContext(`${sliceFunction("attachGpuRenderer")}\nthis.attach = attachGpuRenderer;`, ctx);
  return ctx.attach;
}

function fakeTerminal({ refuse = false } = {}) {
  return {
    loaded: [],
    loadAddon(addon) {
      if (refuse) throw new Error("WebGL2 not supported");
      this.loaded.push(addon);
    },
  };
}

class FakeWebgl {
  constructor() { this.disposed = 0; this.lossHandlers = []; }
  onContextLoss(fn) { this.lossHandlers.push(fn); }
  dispose() { this.disposed += 1; }
}

{
  const attach = run({});
  const t = fakeTerminal();
  check("no addon loaded: stays on the DOM renderer", attach(t) === null && t.loaded.length === 0);
}

{
  const attach = run({ WebglAddon: { WebglAddon: FakeWebgl } });
  const t = fakeTerminal();
  const gl = attach(t);
  check("the addon is loaded into the terminal", gl && t.loaded.length === 1 && t.loaded[0] === gl);
  check("a context-loss handler is registered", gl && gl.lossHandlers.length === 1);
  gl.lossHandlers.forEach((fn) => fn());
  check("losing the context disposes the addon", gl.disposed === 1, gl.disposed);
}

{
  const attach = run({ WebglAddon: { WebglAddon: FakeWebgl } });
  const t = fakeTerminal({ refuse: true });
  let threw = false;
  let out;
  try { out = attach(t); } catch { threw = true; }
  check("a refused load does not throw", !threw);
  check("a refused load returns null", out === null, out);
}

/* What attachGpuRenderer tells the registry, one path at a time. */
function noteRecorder() {
  const notes = [];
  return { notes, RendererState: { note: (kind, t) => notes.push([kind, t]) } };
}

{
  const rec = noteRecorder();
  const attach = run({ RendererState: rec.RendererState });
  const t = fakeTerminal();
  attach(t);
  check("no addon available reports the terminal as unsupported",
    rec.notes.length === 1 && rec.notes[0][0] === "unsupported" && rec.notes[0][1] === t, rec.notes);
}

{
  const rec = noteRecorder();
  const attach = run({ WebglAddon: { WebglAddon: FakeWebgl }, RendererState: rec.RendererState });
  const t = fakeTerminal();
  const gl = attach(t);
  check("a live addon reports the terminal as webgl",
    rec.notes.length === 1 && rec.notes[0][0] === "webgl", rec.notes);
  gl.lossHandlers.forEach((fn) => fn());
  check("a lost context reports the terminal as lost",
    rec.notes.length === 2 && rec.notes[1][0] === "lost" && rec.notes[1][1] === t, rec.notes);
}

{
  const rec = noteRecorder();
  const attach = run({ WebglAddon: { WebglAddon: FakeWebgl }, RendererState: rec.RendererState });
  attach(fakeTerminal({ refuse: true }));
  check("a refused load reports the terminal as unsupported",
    rec.notes.length === 1 && rec.notes[0][0] === "unsupported", rec.notes);
}

/* A page that never defines RendererState (the harness runs this function
   alone) must not throw on the missing registry. */
{
  const attach = run({ WebglAddon: { WebglAddon: FakeWebgl } });
  let threw = false;
  try { attach(fakeTerminal()); } catch { threw = true; }
  check("a missing registry does not break the renderer", !threw);
}

/* The registry itself, sliced from the shipped app.js. */
function sliceRegistry() {
  const marker = "if (!globalThis.RendererState) {";
  const start = src.indexOf(marker);
  if (start < 0) throw new Error("cannot locate the renderer registry");
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth += 1;
    else if (src[j] === "}") { depth -= 1; if (depth === 0) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced renderer registry");
}

{
  const touches = [];
  const ctx = { RenderMeter: { touch: () => touches.push(1) } };
  vm.createContext(ctx);
  vm.runInContext(`var term = null; var cliTerm = null;\n${sliceRegistry()}`, ctx);
  const state = ctx.RendererState;

  check("with no terminal yet the reading is none", state.status() === "none", state.status());
  check("with no terminal yet the line says so",
    /session terminal not open/.test(state.line()) && /CLI terminal not open/.test(state.line()),
    state.line());

  const a = {}, b = {};
  ctx.term = a;
  ctx.cliTerm = b;
  state.note("webgl", a);
  state.note("webgl", b);
  check("two WebGL terminals read as webgl", state.status() === "webgl", state.status());
  check("the line names both terminals as the WebGL canvas",
    /session terminal WebGL canvas/.test(state.line()) && /CLI terminal WebGL canvas/.test(state.line()),
    state.line());

  state.note("lost", b);
  check("one terminal on DOM rows reads as mixed", state.status() === "mixed", state.status());
  check("the line says the context was lost", /context was lost/.test(state.line()), state.line());

  state.note("unsupported", a);
  state.note("unsupported", b);
  check("a browser with no renderer reads as unsupported",
    state.status() === "unsupported", state.status());
  check("the line says the browser gave no WebGL renderer",
    /gave the terminal no WebGL renderer/.test(state.line()), state.line());

  check("a change in the reading asks the meter to repaint", touches.length === 5, touches.length);
}

/* Both terminals are opened, then get the renderer. The session terminal is
   built by term-fit.js (`TermFit.build`, which a canvas tile uses too): it
   opens the grid and then runs the `gpu` hook, and app.js hands it
   attachGpuRenderer for the session screen's grid. */
const termFitSrc = fs.readFileSync(path.join(path.dirname(require.resolve("./gpurender_check.js")),
  "../../src/claude_launcher/web/static/term-fit.js"), "utf8");
check("session terminal gets the WebGL renderer after open()",
  /term\.open\(s\.host\);\s*\n\s*call\(s\.gpu, term\);/.test(termFitSrc)
    && /TermFit\.build\(\{\s*\n\s*host: \$\("terminal"\),[\s\S]{0,200}gpu: typeof attachGpuRenderer === "function" \? attachGpuRenderer : null,/.test(src));
for (const [label, re] of [
  ["CLI terminal", /cliTerm\.open\(\$\("cli-term"\)\);\s*\n\s*attachGpuRenderer\(cliTerm\);/],
]) {
  check(`${label} gets the WebGL renderer after open()`, re.test(src));
}

const at = (needle) => html.indexOf(needle);
const xterm = at('<script src="static/vendor/xterm.js"></script>');
const webgl = at('<script src="static/vendor/addon-webgl.js"></script>');
const app = at('<script src="static/app.js"></script>');
check("index.html loads the WebGL addon", webgl >= 0);
check("…after xterm and before app.js", xterm >= 0 && xterm < webgl && webgl < app, { xterm, webgl, app });

const vendored = fs.readFileSync(path.join(STATIC, "vendor", "addon-webgl.js"), "utf8");
check("the vendored addon is the UMD build defining WebglAddon",
  /e\.WebglAddon=t\(\)/.test(vendored.slice(0, 400)));
const manifest = fs.readFileSync(path.join(STATIC, "vendor", "VENDORED"), "utf8");
check("VENDORED records the addon and its version", /addon-webgl 0\.19\.0/.test(manifest));

process.on("exit", (code) => {
  if (failures) { console.log(`${failures} check(s) failed`); process.exitCode = 1; }
  else if (!code) console.log("all gpu-renderer checks passed");
});
