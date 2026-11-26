/* A canvas tile's HTML view (claunch-1ltfz.3, plan c3-view — the user chose
   "타일 HTML 보기 (이번 배치)" on 2026-11-26).

   The session screen's HTML view (#/log/<name>) is one per page: its pane is
   `#term-log-pane` and its state is the `transcript*` globals. A tile's
   CLI|HTML pair needs the same reading for the tile's own session in the
   tile's own box, so app.js createTranscriptView holds that reading per
   instance. What this check holds it to:

   * two views in two boxes read two sessions' routes and draw each one's
     records into its own pane, never the page's;
   * the poll appends only what is new, the scroll to the top reads the page
     above and keeps the reader where they were, as the page's view does;
   * the format, the filter and the blockbar are the page's one remembered
     choice: a change through the page's setters reaches every tile view;
   * `stop()` ends the poll, leaves the set the setters walk, empties the box,
     and an answer that lands after it draws nothing;
   * a failed read is said in the pane.

   The real functions are sliced out of the shipped app.js and driven against
   a stub DOM (the same arithmetic as transcript_check.js: every row is ROW_H
   tall). */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"), "utf8");

function slice(name) {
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
  if (cond) { console.log(`ok   ${what}`); return; }
  failures += 1;
  console.log(`FAIL ${what}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

const ROW_H = 100;
function mkel(tag) {
  const node = {
    tag, className: "", title: "", dataset: {}, children: [], style: {},
    listeners: {}, parent: null, type: "", name: "", value: "", checked: false,
    scrollTop: 0, clientHeight: 500,
    get scrollHeight() { return this.children.length * ROW_H; },
    classList: {
      add: (c) => { if (!node.className.split(" ").includes(c)) node.className = `${node.className} ${c}`.trim(); },
      remove: (c) => { node.className = node.className.split(" ").filter((x) => x && x !== c).join(" "); },
      contains: (c) => node.className.split(" ").includes(c),
      toggle: (c, on) => (on ? node.classList.add(c) : node.classList.remove(c)),
    },
    appendChild(c) {
      if (c.tag === "#fragment") { for (const k of c.children.slice()) this.appendChild(k); c.children.length = 0; return c; }
      if (c.parent) c.remove();
      this.children.push(c); c.parent = this; return c;
    },
    append(...cs) { for (const c of cs) this.appendChild(c); },
    replaceChildren(...cs) { for (const c of this.children) c.parent = null; this.children = []; this.append(...cs); },
    insertBefore(c, ref) {
      const items = c.tag === "#fragment" ? c.children.splice(0) : [c];
      const at = ref ? this.children.indexOf(ref) : this.children.length;
      this.children.splice(at < 0 ? this.children.length : at, 0, ...items);
      for (const k of items) k.parent = this;
      return c;
    },
    replaceChild(c, old) {
      const at = this.children.indexOf(old);
      if (at >= 0) { this.children[at] = c; c.parent = this; old.parent = null; }
      return old;
    },
    remove() {
      if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
      this.parent = null;
    },
    setAttribute(k, v) { node[`attr:${k}`] = v; },
    addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
    fire(t, ev) { for (const fn of this.listeners[t] || []) fn(ev || { target: this }); },
    get firstChild() { return this.children[0] || null; },
    all() {
      const out = [];
      const walk = (n) => { for (const c of n.children) { out.push(c); walk(c); } };
      walk(this);
      return out;
    },
    querySelector(sel) {
      const cls = sel.slice(1);
      return this.all().find((c) => c.className.split(" ").includes(cls)) || null;
    },
  };
  let text = "";
  Object.defineProperty(node, "textContent", {
    get() { return text; },
    set(v) { text = String(v); node.children.length = 0; },
  });
  return node;
}

function build() {
  const store = {};
  const asked = [];          // ids the code looked up through $()
  const intervals = [];      // [fn, ms, cleared]
  const calls = [];
  const answers = {};        // session -> queue of answers
  const refresh = [];
  const document_ = {
    hidden: false,
    createElement: mkel,
    createDocumentFragment: () => mkel("#fragment"),
    querySelectorAll: () => [],
  };
  async function api(p) {
    calls.push(p);
    const name = decodeURIComponent(p.split("/")[3]);
    const q = answers[name] || [];
    const a = q.shift() || { status: 200, body: { records: [], has_more: false } };
    if (a.wait) await a.wait;
    return { ok: a.status === 200, status: a.status, json: async () => a.body };
  }
  const code = [
    slice("el"), slice("ctxShort"), slice("transcriptPath"), slice("transcriptAtEnd"),
    slice("renderTranscriptRecord"), slice("renderTranscriptBlock"),
    slice("transcriptClipped"), slice("fmtLogTime"), slice("renderTranscriptProse"),
    slice("transcriptBlockKind"),
    "const hiddenSkippedPolls = new Map();", slice("visiblePoll"),
    slice("setTranscriptFormat"), slice("applyTranscriptFilter"), slice("setTranscriptBlockbar"),
    slice("createTranscriptView"),
  ].join("\n");
  const ctx = {};
  new Function(
    "exports", "$", "document", "api", "setInterval", "clearInterval", "localStorage", "globalThis",
    `
function mdInto(node, text) { node.md = text; return node; }
function scheduleTranscriptMinimap() {}
function syncTermHeader() {}
const BASE = "/";
${src.match(/const TRANSCRIPT_FORMAT_KEY = [^;]+;/)[0]}
${src.match(/const TRANSCRIPT_BLOCKBAR_KEY = [^;]+;/)[0]}
${src.match(/const TRANSCRIPT_PAGE = \d+;/)[0]}
${src.match(/const TRANSCRIPT_FOLLOW_MAX = \d+;/)[0]}
${src.match(/const TRANSCRIPT_NEAR_TOP = \d+;/)[0]}
const TRANSCRIPT_NEAR_END = 40;
${src.match(/const TRANSCRIPT_POLL_MS = \d+;/)[0]}
const POLL_STUCK_MS = 60000;
${src.match(/const tileTranscripts = new Set\(\);/)[0]}
let transcriptFormat = "raw";
let transcriptFilter = { thinking: true, tools: true };
let transcriptBlockbar = true;
let transcriptViewSeq = 0;
` + code + `
exports.create = createTranscriptView;
exports.setFormat = setTranscriptFormat;
exports.filter = applyTranscriptFilter;
exports.blockbar = setTranscriptBlockbar;
exports.views = tileTranscripts;
`
  )(ctx, (id) => { asked.push(id); return null; }, document_, api,
    (fn, ms) => { intervals.push({ fn, ms, cleared: false }); return intervals.length; },
    (h) => { if (intervals[h - 1]) intervals[h - 1].cleared = true; },
    { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } },
    { CanvasPage: { refreshHeaders: () => refresh.push(1) }, ChatFilter: null });
  return {
    api: ctx, calls, asked, intervals, refresh, store,
    script: (name, list) => { answers[name] = list.slice(); },
  };
}

const flush = () => new Promise((r) => setImmediate(r));
function recs(from, to, extra) {
  const out = [];
  for (let i = from; i < to; i += 1) {
    out.push({ seq: i, role: i % 2 ? "assistant" : "user", ts: "",
               blocks: [{ type: "text", text: `m${i}` }].concat(extra || []) });
  }
  return out;
}
const rows = (pane) => pane.children.filter((c) => c.className.includes("log-rec")).map((c) => c.dataset.seq);
const parts = (box) => {
  const root = box.children[0];
  return { root, bar: root && root.children[0], pane: root && root.children[1] };
};

(async () => {
  const w = build();
  /* ---- two views, two sessions, two boxes ------------------------------ */
  w.script("s1", [{ status: 200, body: { records: recs(60, 100), has_more: true, cursor: 60, total: 100 } }]);
  w.script("s2", [{ status: 200, body: { records: recs(0, 3), has_more: false, cursor: 0, total: 3 } }]);
  const box1 = mkel("div"), box2 = mkel("div");
  const v1 = w.api.create(box1, "s1");
  const v2 = w.api.create(box2, "s2");
  await flush(); await flush();
  const p1 = parts(box1), p2 = parts(box2);
  check("each view reads its own session's route from the tail",
        w.calls[0] === "/api/sessions/s1/transcript?limit=40"
          && w.calls[1] === "/api/sessions/s2/transcript?limit=40", w.calls);
  check("each box holds its own view: the line block header and one scroller",
        p1.root.className === "log-view-tile" && p1.bar.className.includes("log-format-tabs")
          && p1.pane.className === "log-tile-pane" && p2.pane.className === "log-tile-pane");
  check("the first box draws its session's records, newest at the bottom",
        rows(p1.pane).length === 40 && rows(p1.pane)[39] === "99"
          && p1.pane.scrollTop === p1.pane.scrollHeight, rows(p1.pane).length);
  check("the second box draws the other session's", JSON.stringify(rows(p2.pane)) === '["0","1","2"]', rows(p2.pane));
  check("neither view touches the page's own HTML view",
        !w.asked.includes("term-log-pane"), w.asked);
  check("the format radios are named per view, so two tiles are two groups",
        (() => {
          const r1 = p1.bar.all().filter((n) => n.type === "radio");
          const r2 = p2.bar.all().filter((n) => n.type === "radio");
          return r1.length === 2 && r2.length === 2 && r1[0].name !== r2[0].name
            && r1[0].checked === true && r1[1].checked === false;
        })());
  check("each view polls on the page's interval",
        w.intervals.length === 2 && w.intervals.every((i) => i.ms === 1500 && !i.cleared), w.intervals);

  /* ---- the poll appends what is new --------------------------------- */
  w.script("s1", [{ status: 200, body: { records: recs(95, 102), has_more: true, cursor: 62 } }]);
  await w.intervals[0].fn(); await flush();
  check("a poll appends only records newer than the last drawn",
        rows(p1.pane).length === 42 && rows(p1.pane).slice(-2).join() === "100,101", rows(p1.pane).slice(-3));
  check("a reader at the bottom is followed", p1.pane.scrollTop === p1.pane.scrollHeight);
  check("the other view did not move", rows(p2.pane).length === 3);

  /* ---- scrolling to the top reads the page above ---------------------- */
  w.script("s1", [{ status: 200, body: { records: recs(20, 60), has_more: false, cursor: 20 } }]);
  p1.pane.scrollTop = 0;
  p1.pane.fire("scroll");
  await flush(); await flush();
  check("the page above is asked for with the top cursor",
        w.calls[w.calls.length - 1] === "/api/sessions/s1/transcript?limit=40&before=60", w.calls.slice(-1));
  check("and prepended", rows(p1.pane)[0] === "20" && rows(p1.pane).length === 82, rows(p1.pane).length);
  check("the reader stays on the record they were reading",
        p1.pane.scrollTop === 40 * ROW_H, p1.pane.scrollTop);

  /* ---- the page's one format, filter and fold ---------------------- */
  w.api.setFormat("markdown", false);
  check("a format change reaches the tile view: prose is redrawn as markdown",
        p2.pane.all().some((n) => n.md === "m1"));
  check("and the view's radios follow it",
        p2.bar.all().filter((n) => n.type === "radio").map((n) => n.checked).join() === "false,true");
  w.api.filter({ thinking: false }, false);
  check("the filter reaches every tile view",
        p1.pane.classList.contains("log-hide-thinking") && p2.pane.classList.contains("log-hide-thinking"));
  w.api.blockbar(false);
  check("the blockbar folds every tile view's line block header",
        p1.root.classList.contains("blockbar-off") && p2.root.classList.contains("blockbar-off"));
  check("and the tiles' headers are repainted at once (the blockbar's pressed state)", w.refresh.length === 1);
  w.api.blockbar(true);
  check("and unfolds it", !p1.root.classList.contains("blockbar-off"));
  const fmt = p1.bar.all().filter((n) => n.type === "radio")[0];
  fmt.checked = true;
  fmt.fire("change");
  check("the view's own radio sets the page's format (one choice per browser)",
        p2.pane.all().some((n) => n.className === "log-text" && n.textContent === "m1")
          && !p2.pane.all().some((n) => n.className.includes("log-md")));

  /* ---- stop ------------------------------------------------------- */
  let release;
  w.script("s2", [{ status: 200, wait: new Promise((r) => { release = r; }),
                    body: { records: recs(3, 5), has_more: false } }]);
  const late = w.intervals[1].fn();
  v2.stop();
  release(); await late; await flush();
  check("stop ends the view's poll", w.intervals[1].cleared === true);
  check("stop empties the box", box2.children.length === 0);
  check("stop takes the view out of the set the setters walk", !w.api.views.has(v2) && w.api.views.has(v1));
  check("an answer that lands after stop draws nothing", rows(p2.pane).length === 3, rows(p2.pane));

  /* ---- a failed read is said ----------------------------------------- */
  w.script("s3", [{ status: 404, body: { error: "no such session" } }]);
  const box3 = mkel("div");
  w.api.create(box3, "s3");
  await flush(); await flush();
  check("a failed read is drawn in the pane",
        parts(box3).pane.all().some((n) => /could not read the conversation — no such session/.test(n.textContent)),
        parts(box3).pane.all().map((n) => n.textContent));
  v1.stop();

  console.log(`tiletranscript_check: ${ran - failures}/${ran}`);
  if (failures) process.exit(1);
})().catch((err) => { console.error(err); process.exit(1); });
