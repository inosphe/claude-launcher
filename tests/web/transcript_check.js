/* The transcript page (#/log/<name>): a conversation the terminal cannot hold.

   It exists because a claude session repaints the alternate screen instead of
   scrolling it — nothing reaches any scrollback, so "what did this session say
   an hour ago" has no answer in the pipe. The daemon serves claude's own jsonl
   in pages, and this reads them into an ordinary overflow scroller so the
   BROWSER owns the wheel.

   A page rather than a pane folded over the terminal, which is what the checks
   at the bottom pin: it registers as a view, the hash parser knows it, and
   route() stops its poll on the way out like every other page's stop*. That
   standing is the point — a session already has three readings (terminal, run
   page, trace) and this is the fourth, so it gets a link, a back button, and
   the ability to show an EXITED session (the material is on disk, not in a
   live PTY).

   Which is why the checks below are mostly about not disturbing the reader:
   prepending a page must leave the text they are looking at exactly where it
   was (the classic infinite-scroll trap — insert above someone and the
   browser slides them down by the height of what arrived), and the
   follow-forward must move only a reader who is already at the bottom.

   The real functions are sliced out of the shipped app.js and driven against
   a stub DOM whose scroll geometry is arithmetic we control. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

/* build() runs once per case and cuts the same functions out of the same
   source each time; the cut depends only on the name, so it is kept
   (claunch-lefli). */
const sliced = new Map();
function slice(name) {
  let hit = sliced.get(name);
  if (hit === undefined) { hit = cut(name); sliced.set(name, hit); }
  return hit;
}
function cut(name) {
  let start = src.indexOf(`async function ${name}(`);
  if (start < 0) start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

let failures = 0;
let ran = 0;
function check(what, cond, extra) {
  ran += 1;
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${what}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

/* ---- stub DOM ----------------------------------------------------------
   Every element is ROW_H tall, so scrollHeight is a count and the anchor
   arithmetic the pane does is checkable by hand. */
const ROW_H = 100;

function mkel(tag) {
  const node = {
    tag, className: "", title: "", dataset: {}, children: [], style: {},
    listeners: {}, parent: null, disabled: false,
    scrollTop: 0, clientHeight: 500,
    get scrollHeight() { return this.children.length * ROW_H; },
    classList: {
      add: (c) => { if (!node.className.split(" ").includes(c)) node.className = `${node.className} ${c}`.trim(); },
      remove: (c) => { node.className = node.className.split(" ").filter((x) => x && x !== c).join(" "); },
      contains: (c) => node.className.split(" ").includes(c),
      toggle: (c, on) => (on ? node.classList.add(c) : node.classList.remove(c)),
    },
    appendChild(c) {
      // A fragment splices its own children in, like the real thing.
      if (c.tag === "#fragment") { for (const k of c.children) this.appendChild(k); return c; }
      this.children.push(c); c.parent = this; return c;
    },
    insertBefore(c, ref) {
      if (c.tag === "#fragment") {
        const at = ref ? this.children.indexOf(ref) : this.children.length;
        this.children.splice(at < 0 ? this.children.length : at, 0, ...c.children);
        for (const k of c.children) k.parent = this;
        return c;
      }
      const at = ref ? this.children.indexOf(ref) : this.children.length;
      this.children.splice(at < 0 ? this.children.length : at, 0, c);
      c.parent = this;
      return c;
    },
    replaceChild(c, old) {
      const at = this.children.indexOf(old);
      if (at >= 0) { this.children[at] = c; c.parent = this; old.parent = null; }
      return old;
    },
    get offsetTop() { return this.parent ? this.parent.children.indexOf(this) * ROW_H : 0; },
    get offsetHeight() { return ROW_H; },
    remove() {
      if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
    },
    setAttribute(k, v) { node[`attr:${k}`] = v; },
    addEventListener(t, fn) { this.listeners[t] = fn; },
    get firstChild() { return this.children[0] || null; },
    querySelector(sel) {
      const cls = sel.slice(1);
      const walk = (n) => {
        for (const c of n.children) {
          if (c.className.split(" ").includes(cls)) return c;
          const hit = walk(c);
          if (hit) return hit;
        }
        return null;
      };
      return walk(this);
    },
  };
  let text = "";
  Object.defineProperty(node, "textContent", {
    get() { return text; },
    set(v) { text = String(v); node.children.length = 0; },
  });
  Object.defineProperty(node, "innerHTML", {
    get() { return ""; },
    set() { node.children.length = 0; },
  });
  return node;
}

function build() {
  const nodes = {
    "term-log": mkel("button"),
    "term-log-pane": mkel("div"),
    "log-title": mkel("span"),
    "log-back": mkel("a"),
    "log-minimap": mkel("div"),
    "log-new": mkel("button"),
    "log-progress": mkel("span"),
    "log-load-all": mkel("button"),
  };
  const radios = ["raw", "markdown"].map((value) => ({ value, checked: false }));
  const store = {};
  const document_ = {
    createElement: mkel,
    createDocumentFragment: () => mkel("#fragment"),
    querySelectorAll: (sel) => (sel === 'input[name="log-format"]' ? radios : []),
  };
  const localStorage_ = {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
  };

  const calls = [];
  let answers = [];
  async function api(p) {
    calls.push(p);
    const a = answers.shift() || { status: 200, body: { records: [], has_more: false } };
    if (a.wait) await a.wait;
    return { ok: a.status === 200, status: a.status, json: async () => a.body };
  }

  const ctx = {};
  const code = [
    slice("el"), slice("ctxShort"), slice("shadowHash"), slice("transcriptPath"),
    slice("transcriptIsOpen"), slice("openTranscript"), slice("closeTranscript"),
    slice("onTranscriptScroll"), slice("transcriptAtEnd"),
    slice("loadTranscriptPage"), slice("renderTranscriptPage"),
    slice("renderTranscriptRecord"), slice("renderTranscriptBlock"),
    slice("transcriptClipped"), slice("fmtLogTime"),
    slice("renderTranscriptProse"), slice("setTranscriptFormat"),
    "const hiddenSkippedPolls = new Map();", slice("visiblePoll"),
    slice("startTranscriptPoll"), slice("stopTranscriptPoll"), slice("pollTranscript"),
    slice("setTranscriptUnread"), slice("onTranscriptNewClick"),
    slice("transcriptBlockKind"), slice("transcriptMinimapSegments"),
    slice("scheduleTranscriptMinimap"), slice("renderTranscriptMinimap"),
    slice("syncTranscriptMinimapView"),
    slice("renderTranscriptProgress"), slice("loadTranscriptAll"),
  ].join("\n");
  new Function(
    "exports", "$", "document", "api", "setInterval", "clearInterval",
    "Date", "Number", "localStorage",
    `
let shown = null;
function showView(v) { shown = v; }
// The real renderer is covered by its own checks; here only WHICH path a
// block took matters, so the stub records the text it was handed.
function mdInto(node, text) { node.md = text; return node; }
const BASE = "/";
${src.match(/const TRANSCRIPT_FORMAT_KEY = [^;]+;/)[0]}
let transcriptFormat = "raw";
const TRANSCRIPT_PAGE = 40;
${src.match(/const TRANSCRIPT_PAGE_MAX = \d+;/)[0]}
${src.match(/const TRANSCRIPT_FOLLOW_MAX = \d+;/)[0]}
const TRANSCRIPT_NEAR_TOP = 400;
const TRANSCRIPT_NEAR_END = 40;
${src.match(/const TRANSCRIPT_POLL_MS = \d+;/)[0]}
let transcriptUnread = 0, transcriptMinimapFrame = 0;
let transcriptName = null, transcriptMachine = null, transcriptCursor = null, transcriptSeen = -1;
let transcriptMore = false, transcriptBusy = false, transcriptTimer = null;
let transcriptGeneration = 0;
let transcriptTotal = null, transcriptKeepAll = false, transcriptLoadingAll = false;
` + code + `
exports.open = openTranscript;
exports.close = closeTranscript;
exports.scroll = onTranscriptScroll;
exports.poll = pollTranscript;
exports.shown = () => shown;
exports.setFormat = setTranscriptFormat;
exports.newClick = onTranscriptNewClick;
exports.loadAll = loadTranscriptAll;
exports.segments = () => transcriptMinimapSegments($("term-log-pane"));
Object.defineProperty(exports, "unread", { get: () => transcriptUnread });
Object.defineProperty(exports, "format", { get: () => transcriptFormat });
Object.defineProperty(exports, "isOpen", { get: () => transcriptIsOpen() });
Object.defineProperty(exports, "name", { get: () => transcriptName });
Object.defineProperty(exports, "machine", { get: () => transcriptMachine });
Object.defineProperty(exports, "cursor", { get: () => transcriptCursor });
Object.defineProperty(exports, "more", { get: () => transcriptMore });
Object.defineProperty(exports, "polling", { get: () => transcriptTimer !== null });
`
  )(ctx, (id) => nodes[id], document_, api,
    () => 1, () => {}, Date, Number, localStorage_);

  return {
    api: ctx, nodes, calls, radios, store,
    pane: nodes["term-log-pane"],
    script: (list) => { answers = list.slice(); },
  };
}

const flush = () => new Promise((r) => setImmediate(r));

function recs(from, to) {
  const out = [];
  for (let i = from; i < to; i += 1) {
    out.push({ seq: i, role: i % 2 ? "assistant" : "user", ts: "",
               blocks: [{ type: "text", text: `m${i}` }] });
  }
  return out;
}

const texts = (pane) => pane.children
  .filter((c) => c.className.includes("log-rec"))
  .map((c) => c.dataset.seq);

/* --- opening reads the tail and lands at the bottom ---------------------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(60, 100), has_more: true, cursor: 60, total: 100 } }]);
  w.api.open("s8");
  await flush(); await flush();

  check("the page is open", w.api.isOpen === true);
  check("and the view system was told which page this is",
        w.api.shown() === "log", w.api.shown());
  check("the head names the session", w.nodes["log-title"].textContent === "s8",
        w.nodes["log-title"].textContent);
  check("and the way back points at its terminal",
        w.nodes["log-back"].href === "#/s/s8", w.nodes["log-back"].href);
  check("it asked for the tail — no cursor on the first page",
        w.calls[0].includes("/transcript?limit=") && !w.calls[0].includes("before="),
        w.calls[0]);
  check("the records landed", texts(w.pane).length === 40, texts(w.pane).length);
  check("scrolled to the newest", w.pane.scrollTop === w.pane.scrollHeight,
        { top: w.pane.scrollTop, h: w.pane.scrollHeight });
  check("and the follow-forward is running", w.api.polling === true);
  check("and the follow-forward is running", w.api.polling === true);
})();

/* --- scrolling up prepends, and holds the reader exactly still ----------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(60, 100), has_more: true, cursor: 60, total: 100 } }]);
  w.api.open("s8");
  await flush(); await flush();

  // The reader flicks up to the top of what is loaded.
  w.pane.scrollTop = 100;
  const heightBefore = w.pane.scrollHeight;
  w.script([{ status: 200, body: { records: recs(20, 60), has_more: true, cursor: 20, total: 100 } }]);
  w.api.scroll();
  await flush(); await flush();

  check("it asked for the page above, from the cursor",
        w.calls[1].includes("before=60"), w.calls[1]);
  check("the older records went on top",
        texts(w.pane)[0] === "20" && texts(w.pane).length === 80, texts(w.pane).slice(0, 3));
  const grew = w.pane.scrollHeight - heightBefore;
  check("and the reader did not move: scrollTop grew by exactly the height"
        + " of what was inserted above them",
        w.pane.scrollTop === 100 + grew, { top: w.pane.scrollTop, grew });
  check("the cursor walked back with them", w.api.cursor === 20, w.api.cursor);
})();

/* --- "load all": everything above in the largest pages, reader held still,
   with loaded / total on the line block header -------------------------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(400, 440), has_more: true, cursor: 400, total: 440 } }]);
  w.api.open("s8");
  await flush(); await flush();

  const label = w.nodes["log-progress"];
  const button = w.nodes["log-load-all"];
  check("the header says how much of the whole is loaded",
        label.textContent === "40 / 440 records · 9%", label.textContent);
  check("and offers to load the rest", !button.classList.contains("hidden"));

  const top = w.pane.scrollTop;
  const heightBefore = w.pane.scrollHeight;
  w.script([
    { status: 200, body: { records: recs(200, 400), has_more: true, cursor: 200, total: 440 } },
    { status: 200, body: { records: recs(0, 200), has_more: false, cursor: 0, total: 440 } },
  ]);
  const walk = w.api.loadAll();
  check("while it walks the button is disabled", button.disabled === true);
  await walk;

  check("it asked in the daemon's largest pages, from the cursor up",
        w.calls[1].includes("limit=200") && w.calls[1].includes("before=400")
        && w.calls[2].includes("before=200"), w.calls);
  check("and stopped at the top", w.calls.length === 3 && w.api.more === false, w.calls);
  check("the whole conversation is on the page",
        texts(w.pane).length === 440 && texts(w.pane)[0] === "0", texts(w.pane).length);
  check("the reader did not move",
        w.pane.scrollTop === top + (w.pane.scrollHeight - heightBefore),
        { top: w.pane.scrollTop });
  check("the header reads all of it", label.textContent === "440 / 440 records · 100%",
        label.textContent);
  check("and the button is down: nothing is left above",
        button.classList.contains("hidden") && button.disabled === false);

  // The follow-forward no longer trims the top past TRANSCRIPT_FOLLOW_MAX.
  w.script([{ status: 200, body: { records: recs(440, 700), has_more: true, cursor: 500, total: 700 } }]);
  w.api.poll();
  await flush(); await flush();
  check("after load all, the follow-forward keeps everything",
        texts(w.pane).length === 700 && w.api.cursor === 0, { n: texts(w.pane).length, c: w.api.cursor });
  check("and the count follows the file", label.textContent === "700 / 700 records · 100%",
        label.textContent);
})();

/* --- a failed page stops the walk and leaves the button for another try --- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(400, 440), has_more: true, cursor: 400, total: 440 } }]);
  w.api.open("s8");
  await flush(); await flush();
  w.script([{ status: 500, body: { error: "boom" } }]);
  await w.api.loadAll();
  const button = w.nodes["log-load-all"];
  check("one failed page ends the walk", w.calls.length === 2, w.calls);
  check("and the button is back, enabled",
        !button.classList.contains("hidden") && button.disabled === false
        && button.textContent === "load all");
  check("the count is unchanged", w.nodes["log-progress"].textContent === "40 / 440 records · 9%");
})();

/* --- the top is the end of the asking ------------------------------------ */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(0, 40), has_more: false, cursor: 0, total: 40 } }]);
  w.api.open("s8");
  await flush(); await flush();

  check("a first page that reached the top says so", w.api.more === false);
  w.pane.scrollTop = 0;
  w.api.scroll();
  await flush();
  check("so scrolling further up asks for nothing", w.calls.length === 1, w.calls);
})();

/* --- one fetch at a time -------------------------------------------------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(60, 100), has_more: true, cursor: 60, total: 100 } },
            { status: 200, body: { records: recs(20, 60), has_more: true, cursor: 20, total: 100 } }]);
  w.api.open("s8");
  await flush(); await flush();
  w.pane.scrollTop = 0;
  // A flick fires scroll on every frame; only one page may go out.
  w.api.scroll(); w.api.scroll(); w.api.scroll(); w.api.scroll();
  await flush(); await flush();
  check("a flick does not send a page request per frame",
        w.calls.length === 2, w.calls);
})();

/* --- the follow-forward moves only a reader at the bottom ---------------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(60, 100), has_more: true, cursor: 60, total: 100 } }]);
  w.api.open("s8");
  await flush(); await flush();

  // Sitting at the bottom: a new turn arrives under them.
  w.script([{ status: 200, body: { records: recs(60, 102), has_more: true, cursor: 60, total: 102 } }]);
  w.api.poll();
  await flush(); await flush();
  check("only the records they had not seen are appended",
        texts(w.pane).length === 42 && texts(w.pane)[41] === "101",
        texts(w.pane).slice(-3));
  check("the top cursor did not move — scrolling up still resumes at 60",
        w.api.cursor === 60, w.api.cursor);
  check("and they were carried to the newest", w.pane.scrollTop === w.pane.scrollHeight);

  // Scrolled up to read something: the new turns still arrive (the page is
  // live), but nothing may drag the reader back.
  w.pane.scrollTop = 500;
  w.script([{ status: 200, body: { records: recs(60, 104), has_more: true, cursor: 60, total: 104 } }]);
  w.api.poll();
  await flush(); await flush();
  check("a reader who scrolled up is still polled — the page is live",
        w.calls.length === 3, w.calls.length);
  check("the new turns are appended below them",
        texts(w.pane).length === 44 && texts(w.pane)[43] === "103", texts(w.pane).slice(-2));
  check("and they are left exactly where they were", w.pane.scrollTop === 500, w.pane.scrollTop);
  const chip = w.nodes["log-new"];
  check("the arrivals are counted on the jump button",
        w.api.unread === 2 && !chip.classList.contains("hidden")
        && chip.textContent === "↓ 2 new turns", [w.api.unread, chip.className, chip.textContent]);

  w.script([{ status: 200, body: { records: recs(60, 105), has_more: true, cursor: 60, total: 105 } }]);
  w.api.poll();
  await flush(); await flush();
  check("the count adds up across polls", w.api.unread === 3, w.api.unread);

  w.api.newClick();
  check("pressing it goes to the newest and clears the count",
        w.pane.scrollTop === w.pane.scrollHeight && w.api.unread === 0
        && chip.classList.contains("hidden"), [w.pane.scrollTop, w.api.unread, chip.className]);

  w.pane.scrollTop = 500;
  w.script([{ status: 200, body: { records: recs(60, 106), has_more: true, cursor: 60, total: 106 } }]);
  w.api.poll();
  await flush(); await flush();
  check("a later arrival raises it again", w.api.unread === 1, w.api.unread);
  w.pane.scrollTop = w.pane.scrollHeight;
  w.api.scroll();
  check("scrolling down to the end by hand clears it too", w.api.unread === 0, w.api.unread);
})();

/* --- the timeline: one mark per run of a kind, coloured by who spoke ----- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { total: 3, has_more: true, cursor: 7, records: [
    { seq: 7, role: "user", ts: "", blocks: [{ type: "text", text: "do it" }] },
    { seq: 8, role: "assistant", ts: "", blocks: [
      { type: "thinking", text: "hm" },
      { type: "text", text: "ok" },
      { type: "tool_use", name: "Bash", text: "ls" },
      { type: "tool_use", name: "Bash", text: "pwd" },
    ] },
    { seq: 9, role: "user", ts: "", blocks: [
      { type: "tool_result", text: "a" },
      { type: "tool_result", text: "b", error: true },
    ] },
  ] } }]);
  w.api.open("mm");
  await flush(); await flush();

  const kinds = (seq) => {
    const rec = w.pane.children.find((c) => c.dataset.seq === seq);
    return rec.children.map((c) => c.dataset.kind || "-").join(",");
  };
  check("a user turn's text is marked as the user's", kinds("7") === "-,user", kinds("7"));
  check("each assistant block is marked with what it is",
        kinds("8") === "-,thinking,assistant,tool,tool", kinds("8"));
  check("tool output is a result, and a failed one an error, under the assistant",
        kinds("9") === "-,result,error", kinds("9"));

  const segs = w.api.segments();
  check("adjacent blocks of one kind make one mark",
        segs.map((s) => s.kind).join(",") === "user,thinking,assistant,tool,result,error"
        && segs.find((s) => s.kind === "tool").count === 2,
        segs.map((s) => `${s.kind}x${s.count}`));
  // The stub's rows are a fixed height whatever they hold, so only the
  // arithmetic is checkable here, not a real layout: the first mark starts at
  // its record's offset plus its own, over the pane's whole scroll height.
  check("marks are measured against the pane's scroll height",
        segs[0].top === (0 + 100) / w.pane.scrollHeight
        && segs.every((s) => s.height === 100 * (s.kind === "tool" ? 2 : 1) / w.pane.scrollHeight),
        segs);

  const map = w.nodes["log-minimap"];
  const marks = map.children.filter((c) => c.className === "log-mm-seg");
  check("the minimap draws one node per mark, with its kind",
        marks.length === segs.length && marks[0].dataset.kind === "user", marks.length);
  check("placed by percentage", /%$/.test(marks[0].style.top) && /%$/.test(marks[0].style.height),
        marks[0].style);
  check("with a box for the part on screen", !!map.querySelector(".log-mm-view"));
  check("and a mark that older turns exist above what is loaded",
        map.classList.contains("has-more"));

  w.api.close();
  check("closing the page empties the timeline",
        map.children.filter((c) => c.className === "log-mm-seg").length === 0);
})();

/* --- the session line stays on the transcript of the attached session ---- */
{
  const decide = (current, name, machine) => new Function(
    "currentName", "transcriptName", "transcriptMachine",
    `${slice("sessionLineOnPage")}; return sessionLineOnPage;`)(current, name, machine);
  check("the terminal page always carries it", decide("s1", null, null)("terminal") === true);
  check("the transcript of the attached session carries it",
        decide("s1", "s1", null)("log") === true);
  check("another session's transcript does not — it would send to s1",
        decide("s1", "s2", null)("log") === false);
  check("nor a remote shadow's of the same name",
        decide("s1", "s1", "pcA")("log") === false);
  check("nor with nothing attached", decide(null, "s1", null)("log") === false);
  check("other pages never", decide("s1", "s1", null)("beads") === false);
  check("showView hands the footer to syncSessionLine",
        /function showView[\s\S]{0,2000}syncSessionLine\(\)/.test(src));
  check("openTranscript re-syncs it once the page knows its session",
        /transcriptMachine = machine;[\s\S]{0,200}syncSessionLine\(\)/.test(src));
  check("the preset strip and prompter row follow the same rule",
        /sessionLineOnPage\(page\) && !!currentName && !sessionEnded, sendPromptPreset/.test(src)
        && /const onTerminal = typeof currentPage === "undefined" \|\| sessionLineOnPage\(currentPage\)/.test(src));
}

/* --- leaving the page stops it, and coming back starts clean ------------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(0, 10), has_more: false, cursor: 0, total: 10 } }]);
  w.api.open("s8");
  await flush(); await flush();
  check("open on s8", w.api.isOpen === true && w.api.name === "s8");

  // route() calls this centrally on the way out, like every other page's stop.
  w.api.close();
  check("the page forgets its session — a conversation moves on while you are"
        + " away, so coming back should land at the bottom, not at a cursor"
        + " into a stale page",
        w.api.isOpen === false && w.api.name === null);
  check("and the follow-forward stopped with it", w.api.polling === false);
  check("leaving releases the conversation DOM", w.pane.children.length === 0);

  // Back again: a fresh read, not a resumed one.
  w.script([{ status: 200, body: { records: recs(0, 12), has_more: false, cursor: 0, total: 12 } }]);
  w.api.open("s8");
  await flush(); await flush();
  check("returning re-reads the tail", w.calls.length === 2, w.calls.length);
  check("and the poll is running again", w.api.polling === true);
})();

/* --- re-entering the page already on screen must not reload it ----------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(60, 100), has_more: true, cursor: 60, total: 100 } }]);
  w.api.open("s8");
  await flush(); await flush();
  w.pane.scrollTop = 700;               // the reader has scrolled somewhere

  w.api.open("s8");                     // the same route, hit again
  await flush(); await flush();
  check("re-entering the open page fetches nothing", w.calls.length === 1, w.calls);
  check("and leaves the reader where they were", w.pane.scrollTop === 700,
        w.pane.scrollTop);

  // Another session, though, IS a different page.
  w.script([{ status: 200, body: { records: recs(0, 5), has_more: false, cursor: 0, total: 5 } }]);
  w.api.open("s9");
  await flush(); await flush();
  check("a different session re-reads", w.calls.length === 2, w.calls.length);
  check("under its own name", w.api.name === "s9", w.api.name);
  check("with the head and the way back repointed",
        w.nodes["log-title"].textContent === "s9"
        && w.nodes["log-back"].href === "#/s/s9",
        [w.nodes["log-title"].textContent, w.nodes["log-back"].href]);
})();

/* --- a session with no conversation says so, once ------------------------ */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: [], has_more: false, source: null, total: 0 } }]);
  w.api.open("s8");
  await flush(); await flush();
  const note = w.pane.querySelector(".log-note");
  check("an empty conversation is explained, not left blank",
        note && note.textContent.includes("no conversation"),
        note && note.textContent);
})();

/* --- a refusal is reported rather than swallowed ------------------------- */
(async () => {
  const w = build();
  w.script([{ status: 500, body: null }]);
  w.api.open("s8");
  await flush(); await flush();
  const note = w.pane.querySelector(".log-note");
  check("a failed page says why", note && note.textContent.includes("could not read"),
        note && note.textContent);
})();

/* --- blocks: prose whole, tool traffic clipped and labelled -------------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { total: 1, has_more: false, cursor: 0, records: [{
    seq: 0, role: "assistant", ts: "2026-08-25T01:02:03Z", blocks: [
      { type: "text", text: "the prose" },
      { type: "thinking", text: "weighing it" },
      { type: "tool_use", name: "Bash", id: "t1", text: "{cmd}", clipped: true, full: 4000 },
      { type: "tool_result", id: "t1", error: true, text: "boom", clipped: false },
    ],
  }] } }]);
  w.api.open("s8");
  await flush(); await flush();

  const rec = w.pane.querySelector(".log-rec");
  const kinds = rec.children.map((c) => c.className);
  check("the record carries a head and one node per block",
        kinds.length === 5 && kinds[0] === "log-head", kinds);
  check("prose is prose", rec.querySelector(".log-text").textContent === "the prose");
  check("thinking is set apart", !!rec.querySelector(".log-think"));
  const pre = rec.querySelector(".log-pre");
  check("a clipped block says how much it is holding back",
        pre.textContent.includes("more characters"), pre.textContent);
  check("an errored result is marked as one",
        !!kinds.find((c) => c.includes("log-err")), kinds);
})();

/* --- a tool result is the assistant's output, not the user's ------------- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { total: 1, has_more: false, cursor: 0, records: [{
    seq: 4, role: "user", ts: "", blocks: [
      { type: "tool_result", id: "t1", text: "the output", clipped: false },
    ],
  }] } }]);
  w.api.open("s8");
  await flush(); await flush();

  const rec = w.pane.querySelector(".log-rec");
  check("a tool result does not read as the user's turn",
        rec && rec.classList.contains("log-asst") && !rec.classList.contains("log-user"),
        rec && rec.className);
  const role = w.pane.querySelector(".log-role");
  check("and carries the assistant's label",
        role && role.textContent === "assistant", role && role.textContent);
})();

/* --- Raw text | Markdown: prose switches renderer, tool output does not ---- */
(async () => {
  const w = build();
  const mixed = [
    { seq: 0, role: "assistant", ts: "", blocks: [
      { type: "thinking", text: "*hm*" },
      { type: "text", text: "**bold** reply" },
      { type: "tool_use", name: "Bash", text: "ls **x**" },
    ] },
    { seq: 1, role: "user", ts: "", blocks: [{ type: "text", text: "# title" }] },
  ];
  w.script([{ status: 200, body: { records: mixed, cursor: 0, has_more: false } }]);
  w.api.open("fmt");
  await flush(); await flush();

  const find = (cls) => {
    const out = [];
    const walk = (n) => { for (const c of n.children) {
      if (c.className.split(" ").includes(cls)) out.push(c); walk(c); } };
    walk(w.pane);
    return out;
  };
  check("raw is the default: prose is drawn as typed",
        w.api.format === "raw" && find("log-text").length === 3 && find("log-md").length === 0,
        { format: w.api.format, text: find("log-text").length, md: find("log-md").length });

  w.api.setFormat("markdown");
  check("switching to markdown redraws the loaded prose through mdInto",
        find("log-md").length === 3 && find("log-text").length === 0,
        { text: find("log-text").length, md: find("log-md").length });
  check("with the text it was written as",
        find("log-md").map((n) => n.md).join("|") === "*hm*|**bold** reply|# title",
        find("log-md").map((n) => n.md));
  check("tool traffic stays preformatted",
        find("log-pre").length === 1 && find("log-pre")[0].textContent === "ls **x**");
  check("no refetch — the records rode on the nodes", w.calls.length === 1, w.calls);
  check("the records stay in order", texts(w.pane).join(",") === "0,1", texts(w.pane));
  check("the radios follow the choice",
        w.radios.find((r) => r.value === "markdown").checked
        && !w.radios.find((r) => r.value === "raw").checked);
  check("and the choice is remembered for this browser",
        w.store["claunch_transcript_format:/"] === "markdown", w.store);

  w.script([{ status: 200, body: { records: [
    { seq: 2, role: "assistant", ts: "", blocks: [{ type: "text", text: "_new_" }] },
  ], cursor: 0, has_more: false } }]);
  w.api.poll();
  await flush(); await flush();
  check("records that arrive later are drawn in the chosen format",
        find("log-md").length === 4 && find("log-md")[3].md === "_new_");

  w.api.setFormat("raw", false);
  check("switching back draws them as typed again",
        find("log-text").length === 4 && find("log-md").length === 0);
  check("and a sync without remembering leaves storage alone",
        w.store["claunch_transcript_format:/"] === "markdown", w.store);
  check("an unknown value falls back to raw",
        (w.api.setFormat("html", false), w.api.format === "raw"));
})();

/* --- switching format holds a reader who scrolled up on their record ----- */
(async () => {
  const w = build();
  w.script([{ status: 200, body: { records: recs(0, 40), cursor: 0, has_more: false } }]);
  w.api.open("anchor");
  await flush(); await flush();
  w.pane.scrollTop = 1250;   // mid-conversation: record 13 is the first at/below the edge
  w.api.setFormat("markdown", false);
  check("the first visible record keeps its offset from the top edge",
        w.pane.scrollTop === 1250, w.pane.scrollTop);
  w.pane.scrollTop = w.pane.scrollHeight - w.pane.clientHeight;
  w.api.setFormat("raw", false);
  check("a reader at the bottom stays at the bottom",
        w.pane.scrollTop === w.pane.scrollHeight, w.pane.scrollTop);
})();

/* --- a remote shadow's transcript (#/rlog/<machine>/<name>) ---------------
   The shadow terminal takes no scroll and a claude session keeps nothing in
   scrollback, so this page is where another daemon's session is read. The
   same page: only the source of the pages (the host, via /api/shadows) and
   where Back goes change. And the remote `s8` is never the local `s8` --
   not to the fetch and not to the "already open" check. */
(async () => {
  const w = build();
  w.script([{ status: 200, body: {
    records: recs(60, 100), has_more: true, cursor: 60, total: 100, available: true,
  } }]);
  w.api.open("s8", "pcA");
  await flush();
  check("a shadow's pages come from its host, through the shadow route",
        w.calls[0] === "/api/shadows/pcA/s8/transcript?limit=40", w.calls);
  check("and are drawn like any conversation",
        texts(w.pane).length === 40 && texts(w.pane)[0] === "60");
  check("the title names the daemon too",
        w.nodes["log-title"].textContent === "s8 @pcA", w.nodes["log-title"].textContent);
  check("Back returns to the shadow view, not the local session of that name",
        w.nodes["log-back"].href === "#/r/pcA/s8", w.nodes["log-back"].href);
  check("the page knows which daemon it reads", w.api.machine === "pcA");

  w.pane.scrollTop = 0;
  w.script([{ status: 200, body: { records: recs(20, 60), has_more: true, cursor: 20 } }]);
  w.api.scroll();
  await flush();
  check("scrolling up asks the host for the page above",
        w.calls.at(-1) === "/api/shadows/pcA/s8/transcript?limit=40&before=60", w.calls);
  w.pane.scrollTop = w.pane.scrollHeight;
  w.api.poll();
  await flush();
  check("and the follow-forward polls the host too",
        w.calls.at(-1) === "/api/shadows/pcA/s8/transcript?limit=40", w.calls);

  const before = w.calls.length;
  w.script([{ status: 200, body: { records: recs(0, 3), has_more: false, cursor: 0,
                                    source: "/x.jsonl" } }]);
  w.api.open("s8");
  await flush();
  check("the local s8 is another page, not a re-entry of the remote one",
        w.calls.length === before + 1 && w.calls.at(-1) === "/api/sessions/s8/transcript?limit=40",
        w.calls.slice(before));
  check("its records replace the remote ones", texts(w.pane).join(",") === "0,1,2",
        texts(w.pane));
  check("and it gets its own title and Back again",
        w.nodes["log-title"].textContent === "s8" && w.nodes["log-back"].href === "#/s/s8"
        && w.api.machine === null);
})();

(async () => {
  const w = build();
  w.script([{ status: 400, body: {
    error: "peer 'pcA' rejected /peer/shadow/transcript: this daemon does not show its " +
           "sessions' transcripts to peers (daemon.shadow_transcript is off)",
  } }]);
  w.api.open("s9", "pcA");
  await flush();
  const note = w.pane.children[0] && w.pane.children[0].textContent;
  check("a refusal reaches the reader in the host's words, not as a bare status",
        typeof note === "string" && note.includes("daemon.shadow_transcript is off"), note);

  const empty = build();
  empty.script([{ status: 200, body: { records: [], has_more: false, available: true } }]);
  empty.api.open("s9", "pcA");
  await flush();
  check("a host with a file but nothing in it says the conversation is empty",
        empty.pane.children[0].textContent === "this conversation has nothing to show yet",
        empty.pane.children[0].textContent);
  const none = build();
  none.script([{ status: 200, body: { records: [], has_more: false, available: false } }]);
  none.api.open("s9", "pcA");
  await flush();
  check("and one with no file says there is none on file",
        none.pane.children[0].textContent === "no conversation on file for this session",
        none.pane.children[0].textContent);
})();

/* --- the markup and wiring the code reaches for -------------------------- */
{
  const html = fs.readFileSync(
    path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
              "index.html"), "utf8");
  const css = fs.readFileSync(
    path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
              "style.css"), "utf8");
  check("index.html declares the view radios, the line-header button and the pane",
        /name="term-view" value="cli" checked/.test(html)
        && /name="term-view" value="html"/.test(html)
        && /id="term-blockbar"[^>]*class="[^"]*hidden/.test(html)
        && html.includes('id="term-log-pane"'));
  check("the line-header button sits beside the view radios",
        html.indexOf('id="term-blockbar"') > html.indexOf('id="term-view"')
        && html.indexOf('id="term-blockbar"') - html.indexOf('</fieldset>', html.indexOf('id="term-view"')) < 600);
  check("the pane sits in the terminal's own column, after the grid",
        html.indexOf('id="term-log-pane"') > html.indexOf('id="terminal"'));
  check("the page starts hidden, like every other view",
        /id="log-view"[^>]*class="[^"]*hidden/.test(html));
  check("and the scroller inside it is NOT hidden — the view owns that now",
        !/id="term-log-pane"[^>]*class="[^"]*hidden/.test(html));
  check("the view radios walk to the routes rather than toggling a pane",
        /name="term-view"\]'\)\.forEach[\s\S]{0,300}location\.hash = input\.value === "html" \? `#\/log\/\$\{name\}` : `#\/s\/\$\{name\}`/.test(src));
  check("folded into the overflow menu, the view radios come back as buttons",
        /input\[type="radio"\]'\);[\s\S]{0,900}source\.closest\("label"\)[\s\S]{0,400}source\.click\(\)/.test(
          fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher", "web",
                                    "static", "toolbar.js"), "utf8")));
  check("the HTML view folds the page-head and, on request, the line block header",
        /#log-view\.in-session \.page-head\s*\{\s*display:\s*none/.test(css)
        && /#log-view\.in-session\.blockbar-off \.log-format-tabs\s*\{\s*display:\s*none/.test(css));
  check("the legend lives in the line block header",
        html.indexOf('id="log-legend"') > html.indexOf('id="log-format"')
        && html.indexOf('id="log-legend"') < html.indexOf('</fieldset>', html.indexOf('id="log-format"')));
  check("and the tab look stops at the radios' own labels, so the legend's spans keep the row's line",
        /\.session-view-tabs label > span\s*\{[^}]*display:\s*block/.test(css)
        && !/\.session-view-tabs span\s*\{/.test(css)
        && /#log-view \.log-format-tabs label > span\s*\{/.test(css)
        && !/#log-view \.log-format-tabs span\s*\{/.test(css));
  check("the route is registered as a view",
        /log:\s*"log-view"/.test(src));
  check("the hash parser knows it",
        /parts\[0\] === "log" && parts\[1\]/.test(src));
  check("and a shadow's address, onto the same page with its daemon",
        /parts\[0\] === "rlog" && parts\[1\] && parts\[2\]\) \{\s*return \{ page: "log", machine: parts\[1\], name: parts\[2\] \}/.test(src));
  check("which route() hands to the page",
        /case "log": \{[\s\S]{0,900}?openTranscript\(r\.name, r\.machine\);/.test(src));
  check("and route() stops its poll on the way out, like every other page",
        /r\.page !== "log"\) closeTranscript\(\)/.test(src));
  check("the pane is a real scroller — this is the whole feature, so pin it",
        /#term-log-pane\s*\{[^}]*overflow-y:\s*auto/.test(css));
  check("and a flick off its end stays in it",
        /#term-log-pane\s*\{[^}]*overscroll-behavior:\s*contain/.test(css));
  check("the format is a radio group of two, raw checked by default",
        /name="log-format" value="raw" checked/.test(html)
        && /name="log-format" value="markdown"/.test(html));
  check("it sits between the page head and the transcript it formats",
        html.indexOf('id="log-format"') > html.indexOf('id="log-title"')
        && html.indexOf('id="log-format"') < html.indexOf('id="term-log-pane"'));
  // The page is the conversation alone (claunch-two6y): what the 세션 정보 tab
  // showed is the detail panel's Observation section now.
  const observerSrc = fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher", "web",
                                                "static", "observer.js"), "utf8");
  check("the page has no Transcript / 세션 정보 tab row and no info pane",
        !/id="log-tabs"|id="log-info-tab"|id="log-transcript-tab"|id="log-info-pane"/.test(html)
        && !/TranscriptTabs|log-info/.test(src + observerSrc));
  check("the radios are wired to the switch",
        /name="log-format"\]'\)\.forEach[\s\S]{0,160}setTranscriptFormat\(input\.value\)/.test(src));
  check("prose wraps rather than growing a sideways scrollbar",
        /\.log-text\s*\{[^}]*white-space:\s*pre-wrap/.test(css));
  const pre = (css.match(/\n\.log-pre\s*\{[^}]*\}/) || [""])[0];
  check("tool traffic is shown whole: wrapped, with no height cap or scroller of its own",
        /white-space:\s*pre-wrap/.test(pre) && !/max-height/.test(pre) && !/overflow:\s*auto/.test(pre),
        pre);
  check("markdown code and tables wrap inside the transcript too",
        /#term-log-pane \.md-pre\s*\{[^}]*white-space:\s*pre-wrap[^}]*overflow:\s*visible/.test(css)
        && /#term-log-pane \.md-table\s*\{[^}]*overflow:\s*visible/.test(css));
  check("the minimap sits beside the pane, in one row",
        html.indexOf('id="log-body"') < html.indexOf('id="term-log-pane"')
        && html.indexOf('id="term-log-pane"') < html.indexOf('id="log-minimap"')
        && /#log-body\s*\{[^}]*display:\s*flex/.test(css));
  check("the legend names every kind the minimap draws, in the same colour",
        ["user", "assistant", "thinking", "tool", "result", "error"].every(
          (k) => html.includes(`class="log-key" data-kind="${k}"`)
                 && css.includes(`[data-kind="${k}"] { --log-kind-color`)));
  check("the new-turns button starts hidden", /id="log-new"[^>]*class="[^"]*hidden/.test(html));
  check("on the transcript page the footer is ordered under the conversation",
        // the footer is the composer group (presets, prompter row, input bar);
        // order 2, under the split pane (order 1) the HTML view also carries
        /body\[data-page="log"\] #term-composer\s*\{\s*order:\s*2/.test(css));
  check("the minimap's press and drag are wired",
        /map\.addEventListener\("pointerdown"[\s\S]{0,200}seekTranscriptMinimap/.test(src));
}

(async () => {
  const world = build();
  world.script([{ status: 200, body: { records: recs(0, 40), cursor: 0, has_more: false } }]);
  world.api.open("long-running");
  await flush();
  for (let page = 1; page <= 100; page += 1) {
    world.script([{ status: 200, body: {
      records: recs(page * 40, (page + 1) * 40), cursor: page * 40, has_more: true,
    } }]);
    world.api.poll();
    await flush();
  }
  check("following 4040 records retains only the latest 200", texts(world.pane).length === 200);
  check("the retained tail stays current", texts(world.pane).at(-1) === "4039");
  check("evicted history remains pageable", world.api.cursor === 3840 && world.api.more);
  world.pane.scrollTop = 100;
  const height = world.pane.scrollHeight;
  world.script([{ status: 200, body: { records: recs(3800, 3840), cursor: 3800, has_more: true } }]);
  world.api.scroll();
  await flush();
  check("scrolling back reloads the evicted page", world.calls.at(-1).includes("before=3840")
        && texts(world.pane)[0] === "3800" && texts(world.pane).length === 240);
  check("loading older history preserves the scroll position",
        world.pane.scrollTop === 100 + world.pane.scrollHeight - height);
  world.api.close();
  check("closing a long conversation releases all records", world.pane.children.length === 0);
})();

(async () => {
  const world = build();
  let finishOld, finishNew;
  const oldWait = new Promise((resolve) => { finishOld = resolve; });
  const newWait = new Promise((resolve) => { finishNew = resolve; });
  world.script([
    { status: 200, wait: oldWait, body: { records: recs(0, 40), cursor: 0 } },
    { status: 200, wait: newWait, body: { records: recs(100, 140), cursor: 100 } },
  ]);
  world.api.open("reopened");
  world.api.close();
  world.api.open("reopened");
  finishOld();
  await flush();
  check("an earlier visit cannot repopulate the reopened pane", texts(world.pane).length === 0);
  world.api.poll();
  check("a stale completion cannot unlock the current request", world.calls.length === 2);
  finishNew();
  await flush();
  check("the reopened pane uses only its own response", texts(world.pane)[0] === "100"
        && texts(world.pane).length === 40);

  let finishSwitch;
  const switchWait = new Promise((resolve) => { finishSwitch = resolve; });
  world.script([
    { status: 200, wait: switchWait, body: { records: recs(140, 180), cursor: 140 } },
    { status: 200, body: { records: recs(0, 5), cursor: 0 } },
  ]);
  world.api.poll();
  world.api.open("another");
  await flush();
  check("switching sessions starts its own fetch immediately", texts(world.pane).length === 5);
  finishSwitch();
  await flush();
  check("a previous session response cannot add records", texts(world.pane).length === 5);
})();

/* --- the session header on the HTML view (syncTermHeader) ---------------- */
{
  function cls() {
    const set = new Set();
    return { set, toggle: (c, on) => (on ? set.add(c) : set.delete(c)), contains: (c) => set.has(c) };
  }
  function world() {
    const attrs = {};
    const nodes = {
      "term-header": { classList: cls() },
      "term-blockbar": {
        classList: cls(),
        getAttribute: (k) => (k in attrs ? attrs[k] : null),
        setAttribute: (k, v) => { attrs[k] = v; },
      },
      "log-view": { classList: cls() },
    };
    const radios = ["cli", "html"].map((value) => ({ value, checked: false }));
    const env = {};
    const run = new Function("$", "document", "env", `
let currentName = null, currentPage = "home", transcriptName = null, transcriptMachine = null;
let transcriptBlockbar = true;
${slice("sessionLineOnPage")}
${slice("syncTermHeader")}
env.set = (o) => {
  if ("name" in o) currentName = o.name;
  if ("page" in o) currentPage = o.page;
  if ("log" in o) transcriptName = o.log;
  if ("machine" in o) transcriptMachine = o.machine;
  if ("bar" in o) transcriptBlockbar = o.bar;
  syncTermHeader();
};`);
    run((id) => nodes[id],
        { body: { classList: cls() },
          querySelectorAll: (sel) => (sel === 'input[name="term-view"]' ? radios : []) }, env);
    const view = () => radios.find((r) => r.checked)?.value;
    return { nodes, attrs, env, view };
  }
  const w = world();
  w.env.set({ name: "s1", page: "terminal" });
  check("on the terminal the header is up and the view reads CLI",
        !w.nodes["term-header"].classList.contains("hidden") && w.view() === "cli");
  check("and the line-header button is down there",
        w.nodes["term-blockbar"].classList.contains("hidden"));
  w.env.set({ page: "log", log: "s1", machine: null });
  check("on the attached session's transcript the header STAYS up",
        !w.nodes["term-header"].classList.contains("hidden"), [...w.nodes["term-header"].classList.set]);
  check("and the view reads HTML, with the line-header button beside it",
        w.view() === "html" && !w.nodes["term-blockbar"].classList.contains("hidden")
        && w.attrs["aria-pressed"] === "true");
  check("the page is marked as the session's view, line block header shown",
        w.nodes["log-view"].classList.contains("in-session")
        && !w.nodes["log-view"].classList.contains("blockbar-off"));
  w.env.set({ bar: false });
  check("hiding the line block header marks the page and unpresses the button",
        w.nodes["log-view"].classList.contains("blockbar-off") && w.attrs["aria-pressed"] === "false");
  w.env.set({ log: "s2" });
  check("another session's transcript is a page of its own: no header",
        w.nodes["term-header"].classList.contains("hidden")
        && !w.nodes["log-view"].classList.contains("in-session"));
  w.env.set({ log: "s1", machine: "pcA" });
  check("nor a remote shadow's of the same name",
        w.nodes["term-header"].classList.contains("hidden"));
  w.env.set({ name: null, page: "log", log: "s1", machine: null });
  check("nor any transcript while no session is attached",
        w.nodes["term-header"].classList.contains("hidden"));
  w.env.set({ name: "s1", page: "beads" });
  check("and other pages keep the header down, as before",
        w.nodes["term-header"].classList.contains("hidden"));
}

process.on("exit", (code) => {
  if (failures) { console.log(`${failures} check(s) failed`); process.exitCode = 1; }
  else if (!code) console.log(`all ${ran} transcript checks passed`);
});
