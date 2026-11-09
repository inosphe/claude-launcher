/* The session panel's long sections fold (claunch-r9s3j).

   s29's Detail panel carried the scratch directory's every entry, the round's
   every commit and a leader's whole children roster at once, and the section
   a reader actually opened the panel for sat below all of them. So a list
   past its own limit is drawn as a fold: heading, explanation and count stay,
   the rows go behind a toggle.

   Four things must hold. A list under its limit is returned exactly as the
   builder made it (a fold is never decoration). A list over it is wrapped,
   with a toggle that names how many rows are behind it. The open state lives
   outside the panel in sessFoldOpen, keyed by session, so the 2s poll's
   rebuild does not fold it shut under the reader's hand — and so repointing
   the panel at another session does not inherit the fold. And the closed
   fold's body is display:none, so a fold that nothing hides is caught here
   rather than in the browser.

   Slice the real functions out of app.js and drive them against a stub DOM. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);
const css = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "style.css"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}
/* The fold's two constants are read from app.js rather than retyped: a limit
   copied into the harness tests the harness. */
function constLine(name) {
  const m = src.match(new RegExp(`^const ${name} = .*$`, "m"));
  if (!m) throw new Error("missing const " + name);
  return m[0] + "\n";
}

/* ---- stub DOM ---------------------------------------------------------- */
function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), attrs: {}, handlers: {},
    dataset: {}, title: "", disabled: false, type: "", isConnected: true,
    appendChild(c) { this.kids.push(c); return c; },
    append(...cs) { cs.forEach((c) => this.appendChild(c)); },
    addEventListener(k, fn) { (this.handlers[k] ||= []).push(fn); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    get textContent() { return this.text; },
    set textContent(v) { this.text = String(v); },
    get className() { return [...this.classes].join(" "); },
    set className(v) {
      this.classes = new Set(String(v).split(/\s+/).filter(Boolean));
    },
    get innerHTML() { return ""; },
    set innerHTML(v) { this.kids = []; },
    all() {
      const out = [this];
      for (const k of this.kids) out.push(...k.all());
      return out;
    },
    find(cls) { return this.all().filter((n) => n.classes.has(cls)); },
    words() { return this.all().map((n) => n.text).join(" | "); },
  };
  return n;
}
const document = { createElement: (t) => node(t) };
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) String(cls).split(/\s+/).forEach((c) => c && n.classes.add(c));
  if (text !== undefined) n.textContent = text;
  return n;
}

/* The daemon: the storage panel's cached path needs no fetch, so the route
   only has to exist for a test that misses the cache. */
const api = async () => ({ ok: true, status: 200, json: async () => ({}) });

const stubs = `
let refreshes = 0;
function refreshSession() { refreshes += 1; }
let sessionsCache = [];
let sessStorageSeen = new Map();
`;

const ctx = {};
new Function(
  "exports", "document", "el", "api",
  stubs
  + constLine("SESS_FOLD_ROWS") + constLine("sessFoldOpen")
  + slice("sessFold") + slice("localStamp") + slice("storageSize")
  + slice("sessCommits") + slice("renderSessKids") + slice("sessStoragePanel")
  + `
Object.assign(exports, {
  fold: sessFold, open: sessFoldOpen, refreshes: () => refreshes,
  commits: sessCommits, kids: renderSessKids, storage: sessStoragePanel,
  storageSeen: sessStorageSeen, limit: SESS_FOLD_ROWS,
});`)(ctx, document, el, api);

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

/* ---- the fold itself --------------------------------------------------- */
const short = el("div", "rows");
check("a list at the limit is returned as the builder made it",
      ctx.fold("s1", "commits", short, ctx.limit, "commits", 10), short);
check("a list over the limit is wrapped in a fold",
      ctx.fold("s1", "commits", el("div", "rows"), 11, "commits", 10)
        .classes.has("sess-fold"), true);

const body = el("div", "rows");
const folded = ctx.fold("s1", "commits", body, 24, "commits", 10);
check("a closed fold says so in its class", folded.classes.has("folded"), true);
check("the toggle names the rows behind it",
      folded.find("sess-fold-toggle")[0].text, "Show all 24 commits");
check("the toggle is a real button, not a link",
      folded.find("sess-fold-toggle")[0].type, "button");
check("and it reports being collapsed",
      folded.find("sess-fold-toggle")[0].attrs["aria-expanded"], "false");
check("the rows are inside the fold's body, not dropped",
      folded.find("sess-fold-body")[0].kids[0], body);

/* The press is what records the state — the 2s poll rebuilds this panel, so
   a fold held on the node would shut by itself two seconds later. */
folded.find("sess-fold-toggle")[0].handlers.click[0]();
check("pressing the toggle records the section as open",
      ctx.open.has("s1/commits"), true);
check("and asks for the redraw now rather than at the poll's leisure",
      ctx.refreshes(), 1);

const reopened = ctx.fold("s1", "commits", el("div", "rows"), 24, "commits", 10);
check("a rebuilt open fold keeps its body in the flow",
      reopened.classes.has("folded"), false);
check("and its toggle says how to shut it",
      reopened.find("sess-fold-toggle")[0].text, "Hide 24 commits");
check("reporting itself expanded",
      reopened.find("sess-fold-toggle")[0].attrs["aria-expanded"], "true");
reopened.find("sess-fold-toggle")[0].handlers.click[0]();
check("pressing again folds it back", ctx.open.has("s1/commits"), false);

/* A session's fold is that session's: the panel is repointed at another
   session with one click, and a fold carried across would hide rows the
   reader never closed. */
ctx.open.add("s1/commits");
check("another session's fold of the same section starts closed",
      ctx.fold("s2", "commits", el("div", "rows"), 24, "commits", 10)
        .classes.has("folded"), true);
check("the same session reopens where it was left",
      ctx.fold("s1", "commits", el("div", "rows"), 24, "commits", 10)
        .classes.has("folded"), false);
ctx.open.clear();

/* The class is the whole mechanism: without this rule a "fold" hides
   nothing and the panel is as long as it was. */
check("a closed fold's body is taken out of the flow",
      /\.sess-fold\.folded\s+\.sess-fold-body\s*\{[^}]*display:\s*none/.test(css),
      true);

/* ---- commits ----------------------------------------------------------- */
const commitRows = (n) => Array.from({ length: n }, (_, i) => ({
  sha: "0123456789abcdef0123456789abcdef01234567",
  short: "0123456",
  subject: `commit ${i}`,
  committed_at: "2026-08-27T13:14:58+09:00",
}));
const commitDoc = (n) => ({
  session: { name: "s1" },
  commits: { commits: commitRows(n), count: n },
});

let box = ctx.commits(commitDoc(3));
check("a short commit list is not folded", box.find("sess-fold").length, 0);
check("and its rows sit straight in the section", box.kids.some(
  (k) => k.classes.has("sess-commit-list")), true);
check("with the heading still saying the count",
      box.words().includes("Commits (3)"), true);

box = ctx.commits(commitDoc(14));
check("a long commit list folds", box.find("sess-fold").length, 1);
check("every commit is still built behind the fold",
      box.find("sess-commit").length, 14);
check("the heading and the explanation stay outside it",
      box.find("sess-fold")[0].words().includes("Claunch-Session trailer"), false);
check("and the toggle counts them",
      box.find("sess-fold-toggle")[0].text, "Show all 14 commits");

/* ---- a leader's children ---------------------------------------------- */
const bodyEl = node("div");
bodyEl.dataset.slot = "lead1";
ctx.kids(bodyEl, {
  children: Array.from({ length: 12 }, (_, i) => ({
    name: `w${i}`, status: i === 0 ? "idle" : "busy",
  })),
});
check("a long children roster folds", bodyEl.find("sess-fold").length, 1);
check("every child is still listed behind the fold",
      bodyEl.find("sess-kid").length, 12);
/* The nudge is the section's verb and it names the idle children itself; a
   fold over it would hide the only press this panel offers a leader. */
check("the nudge stays outside the fold",
      bodyEl.find("sess-fold")[0].words().includes("Nudge"), false);
check("while still being on the section",
      bodyEl.words().includes("Nudge: reap idle children (1)"), true);

const smallBody = node("div");
smallBody.dataset.slot = "lead2";
ctx.kids(smallBody, { children: [{ name: "w1", status: "busy" }] });
check("one child is not a roster to fold", smallBody.find("sess-fold").length, 0);

/* ---- the scratch directory -------------------------------------------- */
const entries = (n) => Array.from({ length: n }, (_, i) => ({
  path: `dir/file-${i}.log`, bytes: 4096, files: 1,
}));
const storageDoc = (n) => ({
  bytes: 4096 * n, files: n, dirs: 1, scanned_at: "2026-08-27T13:14:58+09:00",
  stale: false, truncated: false, entries: entries(n),
});
ctx.storageSeen.set("s9", { at: Date.now(), doc: storageDoc(3), error: null });
let panel = ctx.storage("s9");
check("a small scratch directory is not folded", panel.find("sess-fold").length, 0);
check("its rows are drawn", panel.find("sess-storage-path").length, 3);

ctx.storageSeen.set("s9", { at: Date.now(), doc: storageDoc(20), error: null });
panel = ctx.storage("s9");
check("a large scratch directory folds", panel.find("sess-fold").length, 1);
check("every entry is still behind the fold",
      panel.find("sess-storage-path").length, 20);
/* What a reader opens Storage for is the total; only the paths are the list
   they open it *then*. So the totals stay outside the fold. */
check("the total stays above the fold",
      panel.find("sess-fold")[0].find("sess-storage-total").length, 0);
check("with its refresh control",
      panel.find("sess-storage-refresh").length, 1);
check("and the toggle says how many entries",
      panel.find("sess-fold-toggle")[0].text, "Show all 20 entries");

if (failures) process.exit(1);
console.log("sessfold_check ok");
