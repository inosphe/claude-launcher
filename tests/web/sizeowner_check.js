/* Who sizes the session, as the web terminal plays it (claunch-tre55).

   Two people looking at one session used to resize it to their own windows
   in turn: every focus and refit claimed the size, the other side redrew
   and claimed it back, and both screens redrew without end. The daemon now
   applies only the size owner's resizes (daemon/ws.py, "Who sizes the
   session"); this pins the client's half:

     - the owner fits the session to its box, as before;
     - a viewer without the size never refits its grid — it mirrors the
       owner's. It asks for the size only while nobody holds it; while
       another viewer does, a refit or a window focus asks nothing, since a
       claim on focus is what handed the size between two windows on every
       click;
     - the header's `take size` button is up only while another viewer
       holds the size, and pressing it steals the size, then resizes the
       session to this window;
     - xterm's own resize event never reaches the daemon from a viewer
       without the size.

   The real functions are sliced out of the shipped app.js and driven
   against a stub world. */
const fs = require("fs");
const path = require("path");

/* term-fit.js (TermFit) is the page script the session terminal's size rules
   and grid recipe live in; app.js reads it as a page global, so it is put on
   this realm's global before any app.js code runs. */
new Function(require("fs").readFileSync(require("path").join(__dirname,
  "../../src/claude_launcher/web/static/term-fit.js"), "utf8"))();
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);
const html = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "index.html"),
  "utf8"
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  // From the end of the parameter list, not the first `{` after the name: a
  // destructured parameter (`function sendOwnSize({ cols, rows })`) would
  // otherwise close the count on its own brace.
  const open = src.indexOf(") {", start);
  if (open < 0) throw new Error(`cannot locate ${name}'s body in app.js`);
  let depth = 0;
  for (let j = open + 2; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function build(o) {
  const sent = [];
  const fits = [];
  const chip = {
    hidden: true, on: {},
    classList: { toggle: (c, on) => { if (c === "hidden") chip.hidden = !!on; } },
    addEventListener: (ev, fn) => { chip.on[ev] = fn; },
  };
  const term = { cols: 80, rows: 24, options: { fontSize: 14 } };
  const fitAddon = {
    fit: () => { fits.push(true); term.cols = 120; term.rows = 40; },
    proposeDimensions: () => ({ cols: 120, rows: 40 }),
  };
  const ws = { readyState: 1, send: (s) => sent.push(JSON.parse(s)) };
  const code = ["screenFit", "setRenderFont", "fitView", "localFit", "requestSize",
    "renderSizeChip", "stealSize", "resyncTerminal"].map(slice).join("\n");
  const api = new Function(
    "$", "WebSocket", "term", "fitAddon", "ws", "canFit", "terminalOnScreen",
    `let sizeOwner = ${o.owner}, sizeHeld = ${o.held};\n` +
    "let screenSizer = null, applyingRemoteResize = false, floatFitQuiet = false;\n" +
    "let sessionEnded = false;\n" +
    "let linkState = \"live\";\nfunction reconnectNow() {}\n" +
    "const fontSize = 14;\nconst VIEW_FONT_MIN = 4;\n" +
    code +
    "\nreturn {localFit, renderSizeChip, stealSize, resyncTerminal," +
    " get owner() { return sizeOwner; } };"
  )((id) => (id === "term-size" ? chip : null), { OPEN: 1 }, term, fitAddon, ws,
    () => true, () => true);
  return { api, sent, fits, chip, term };
}

/* --- the owner fits the session to its box ----------------------------- */
{
  const w = build({ owner: true, held: true });
  w.api.localFit();
  check("the owner refits", w.fits.length === 1, w.fits);
  check("and asks nothing (xterm's resize event carries it)", w.sent.length === 0, w.sent);
  w.api.renderSizeChip();
  check("the owner is offered no take-size button", w.chip.hidden === true);
}

/* --- a viewer without the size mirrors, and asks nothing -------------- */
{
  const w = build({ owner: false, held: true });
  w.api.localFit();
  check("a viewer without the size does not refit its grid", w.fits.length === 0, w.fits);
  check("its grid stays the owner's", w.term.cols === 80 && w.term.rows === 24,
    [w.term.cols, w.term.rows]);
  check("and does not ask for a size another viewer holds", w.sent.length === 0, w.sent);
  w.api.renderSizeChip();
  check("it is offered the take-size button instead", w.chip.hidden === false);
}

/* --- the focus-switch path: window focus on a non-owner is not a claim -- */
{
  const w = build({ owner: false, held: true });
  w.api.resyncTerminal();   // what window "focus" runs
  check("a focused window without the size only asks for a repaint",
    JSON.stringify(w.sent) === JSON.stringify([{ type: "repaint" }]), w.sent);
  check("and keeps mirroring", w.fits.length === 0 && w.term.cols === 80, w.fits);
}

/* --- nobody holds it: no button, the next fit is the claim ------------- */
{
  const w = build({ owner: false, held: false });
  w.api.renderSizeChip();
  check("no button while nobody holds the size", w.chip.hidden === true);
  w.api.localFit();
  check("the fit claims it with this box's dimensions",
    JSON.stringify(w.sent) === JSON.stringify([{ type: "resize", cols: 120, rows: 40 }]),
    w.sent);
  check("without refitting before the daemon grants it", w.fits.length === 0, w.fits);
}

/* --- the steal ---------------------------------------------------------- */
{
  const w = build({ owner: false, held: true });
  w.api.stealSize();
  check("pressing it makes this viewer the owner", w.api.owner === true);
  check("the steal goes first, then this window's size, then a repaint",
    JSON.stringify(w.sent.map((m) => m.type)) === JSON.stringify(["steal", "resize", "repaint"]),
    w.sent);
  check("the size sent is this window's", w.sent[1].cols === 120 && w.sent[1].rows === 40,
    w.sent[1]);
  check("and the button goes away", w.chip.hidden === true);
}

/* --- xterm's resize event is gated on the size ------------------------- */
{
  // freshAttach wires this handler up; the rules it keeps now live in one
  // function so the floating drag's settle sends through the same gate
  // (claunch-arhf5.1). Assert them where they are written.
  const body = slice("freshAttach");
  check("freshAttach wires xterm's resize event to the owner gate",
    /term\.onResize\(sendOwnSize\);/.test(body));
  // The gate is term-fit.js's sendOwnSize; app.js hands it the session
  // screen's own state (applyingRemoteResize, sizeOwner, ws).
  const fitSrc = require("fs").readFileSync(require("path").join(__dirname,
    "../../src/claude_launcher/web/static/term-fit.js"), "utf8");
  const at = fitSrc.indexOf("function sendOwnSize(");
  const hook = fitSrc.slice(at, fitSrc.indexOf("\n    }\n", at));
  check("xterm's own resize reaches the daemon only from the owner",
    /if \(applying\(\)\) return;[\s\S]*?if \(!owner\.get\(\)\) return;[\s\S]*?link\.send/.test(hook)
    && /applying: \(\) => applyingRemoteResize,/.test(src)
    && /owner: \{ get: \(\) => sizeOwner,/.test(src)
    && /link: \(\) => ws,/.test(src));
}

/* --- the button is in the session header ------------------------------- */
{
  const at = html.indexOf('id="term-size"');
  check("the take-size button sits in the terminal header",
    at > html.indexOf('id="term-header"') && at < html.indexOf('id="terminal"'));
  check("and its press is wired", /\$\("term-size"\)\.addEventListener\("click", stealSize\)/.test(src));
  const m = html.indexOf('id="m-size"');
  check("the phone's top bar carries a mirror of it",
    m > html.indexOf('id="mobile-top"') && m < html.indexOf('id="sidebar"'));
  check("and the mirror's press is wired too",
    /\$\("m-size"\)\.addEventListener\("click", stealSize\)/.test(src));
}

/* --- shrinking the glyphs to fit a grid that is not this box's ---------- */
{
  /* fitView steps the font down until a foreign grid fits this box. Each step
     sets the option (xterm re-measures) and proposes dimensions (which
     measures again), and each measurement is a style recalculation and a
     layout of the page — the 2026-11-14 trace caught seven rounds of five of
     them inside one websocket frame, 657 ms (claunch-xi94z). The grid a font
     size renders is inversely proportional to it, so one measurement says
     where to land; these hold both halves: the size it lands on is the one
     the step-by-step search found, and it gets there in a few measurements.

     The cell pitch is modelled as `k / size`, which is what xterm's own
     measurement approximates (the cell is the glyph's advance, and the glyph
     scales with the font). */
  function buildFit({ cols: termCols, rows: termRows, font, kCols, kRows }) {
    let size = font;
    const calls = [];
    const grid = (s) => ({ cols: Math.floor(kCols / s), rows: Math.floor(kRows / s) });
    const term = { cols: termCols, rows: termRows, options: { fontSize: font } };
    const fitAddon = {
      proposeDimensions: () => { calls.push(term.options.fontSize); return grid(term.options.fontSize); },
    };
    // The rule is term-fit.js's (app.js's fitView hands over to it).
    const api = TermFit.sizer({
      term: () => term, fitAddon: () => fitAddon, fontSize: () => font, onScreen: () => true,
    }).fitView;
    api();
    return { size: term.options.fontSize, calls, grid };
  }
  // What the step-by-step loop found: the largest size at or below `font`
  // whose grid covers the session's.
  const stepped = (o) => {
    let s = o.font;
    while (s > 4 && (Math.floor(o.kCols / s) < o.cols || Math.floor(o.kRows / s) < o.rows)) s -= 1;
    return s;
  };
  for (const c of [
    { cols: 200, rows: 30, font: 13, kCols: 1300, kRows: 300 },   // 8 steps below the reader's size
    { cols: 90, rows: 60, font: 13, kCols: 900, kRows: 800 },     // rows bind, not columns
    { cols: 40, rows: 20, font: 13, kCols: 1300, kRows: 300 },    // already fits: no shrink
    { cols: 400, rows: 30, font: 13, kCols: 540, kRows: 300 },    // floor: the grid never fits
  ]) {
    const got = buildFit(c);
    const want = stepped(c);
    check(`fitView lands on the size the step-by-step search found (${JSON.stringify(c)})`,
      got.size === want, { got: got.size, want, sizes: got.calls });
    check(`and it does not measure the page once per pixel of font (${JSON.stringify(c)})`,
      got.calls.length <= 4, { calls: got.calls.length, sizes: got.calls });
    check(`never above the reader's size (${JSON.stringify(c)})`, got.size <= c.font);
    check(`and the grid it lands on covers the session's (${JSON.stringify(c)})`,
      got.size === 4 || (got.grid(got.size).cols >= c.cols && got.grid(got.size).rows >= c.rows),
      got.grid(got.size));
  }
}

if (failures) {
  console.log(`${failures} size-owner check(s) failed`);
  process.exit(1);
}
console.log("all size-owner checks passed");
