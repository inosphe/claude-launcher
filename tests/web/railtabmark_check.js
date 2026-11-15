/* The rail row's "this session has a tab above" mark (claunch-d90yy).

   The tab bar (app.js renderSessionTabs, SessionTabHistory) is a browser-local
   list of at most five recent sessions plus the pins. On a rail of hundreds of
   rows nothing said which of them are already up there, so a reader looking at
   the list could not tell an open session from one they had never opened.

   The mark has to hold four things at once, and each one fails differently:

   1. it is drawn from the tab list and from nothing else — a row whose session
      has no tab must not wear it, or the mark says nothing (the rail's other
      per-row marks are status, and a status is not a tab);
   2. it appears and disappears on the rows ALREADY on screen when the list
      changes — tabs are opened, closed and pinned between two polls, so a mark
      that only arrives with the next rebuild is wrong for up to a poll
      interval, and one that never leaves is wrong forever;
   3. it does not add a line to the card. The rail's height model counts a
      card's lines (railRowKey/railEstimatePx), so a new row child moves every
      offset below it and the virtual scroll's slice drifts;
   4. the stylesheet paints it on every card density, and does not collide with
      the two marks it shares a card with: `.active` (the session on screen,
      3px leading bar in #58a6ff) and the lineage mark (2px leading bar in
      purple).

   Driven through the real refreshSessions and the real syncSessionTabMarks
   against a stub DOM, plus the real stylesheet — because "the class is on the
   row" and "the row looks marked" are different claims, and the second one is
   the one the request was about. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  process.env.RAILTABMARK_APP_JS || path.join(
    __dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);
const css = fs.readFileSync(
  process.env.RAILTABMARK_STYLE_CSS || path.join(
    __dirname, "..", "..", "src", "claude_launcher", "web", "static",
    "style.css"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}
const capLine = src.match(/^const RAIL_MESH_TAGS = .+$/m);
if (!capLine) throw new Error("cannot locate RAIL_MESH_TAGS in app.js");
const titleLine = src.match(/^const SESSION_TAB_MARK_TITLE =\n?[\s\S]*?;\n/m);
if (!titleLine) throw new Error("cannot locate SESSION_TAB_MARK_TITLE in app.js");

/* ---- stub DOM ----------------------------------------------------------
   Richer than the rail's other harnesses in one way: the mark is found by
   descending into the row's name line, so querySelector/querySelectorAll have
   to actually answer for `#session-list li[data-name]`, `.rail-head` and
   `.rail-tab-mark`. Everything else they are asked for answers nothing, the
   way the reduced rail DOM does. */
function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), dataset: {}, style: {},
    title: "", type: "", parent: null,
    appendChild(c) { c.parent = n; n.kids.push(c); return c; },
    append(...cs) { cs.forEach((c) => n.appendChild(c)); },
    addEventListener() {},
    removeChild(c) {
      const i = n.kids.indexOf(c);
      if (i >= 0) n.kids.splice(i, 1);
      c.parent = null;
      return c;
    },
    querySelector(sel) { return n.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) { return matchAll(n, sel); },
    get childNodes() { return n.kids; },
    /* `parent` is how this stub records a child's owner; `parentNode` is the
       name the page's own code uses, so both answer. */
    get parentNode() { return n.parent; },
    set parentNode(v) { n.parent = v; },
    get textContent() { return n.text; },
    set textContent(v) { n.text = String(v); },
    get className() { return [...n.classes].join(" "); },
    set className(v) { n.classes = new Set(String(v).split(/\s+/).filter(Boolean)); },
    get innerHTML() { return ""; },
    set innerHTML(v) { n.kids = []; },
  };
  n.classList = {
    add: (...cs) => cs.forEach((c) => n.classes.add(c)),
    remove: (...cs) => cs.forEach((c) => n.classes.delete(c)),
    contains: (c) => n.classes.has(c),
    toggle: (c, on) => (on ? n.classes.add(c) : n.classes.delete(c)),
  };
  return n;
}
function descendants(n, out = []) {
  for (const k of n.kids) { out.push(k); descendants(k, out); }
  return out;
}
/* Only the three selectors this harness asks for, answered honestly: a
   selector that quietly matched everything would make the emptiness checks
   below pass for the wrong reason. */
function matchAll(root, sel) {
  const all = descendants(root);
  if (sel === "li[data-name]") return all.filter((k) => k.tag === "li" && k.dataset.name);
  if (sel === ".rail-head") return all.filter((k) => k.classes.has("rail-head"));
  if (sel === ".rail-tab-mark") return all.filter((k) => k.classes.has("rail-tab-mark"));
  return [];
}
const document = { createElement: node };
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

const list = node("ul");
let served = { sessions: [] };
let tabs = [];
const api = async () => ({ ok: true, json: async () => served });

/* Everything refreshSessions leans on that is not the mark. Copied from
   railcwd_check's block: these are the same no-ops every rail harness carries,
   and each is another harness's subject. */
const stubs = `
function sessionMatchesFilter() { return true; }
let sessionsCache = [], currentName = null, currentPage = "home";
let attachedPid = null, linkState = "down", sessName = null, snapshotName = null;
function railHeld() { return false; }
let railRedrawPending = false;
function forgetDeadSessions() {}
function refreshResumeChoices() {}
function refreshParentChoices() {}
function renderHome() {}
function syncBulkActions() {}
function syncMobileBars() {}
function renderTermHandle() {}
function applyCflowBadges() {}
function applyGotoFlash() {}
function applyRailQuiet() {}
function applyBriefingCards() {}
function decorateNoteRow(li, s) {}
function decorateProgressRow(li, s) {}
function decorateProcsRow(li, s) {}
function decorateBriefingRow(li, s) {}
function terminalOnScreen() { return false; }
function attach() {}
function setStatusBadge() {}
function ctxNoteOnRow() {}
function ctxRailLine(s) { return el("span", "rail-ctx-line unknown"); }
function railSeenLine(s) { return el("span", "rail-seen"); }
function $(id) { return list; }
let termUp = false, narrow = false;
const MOBILE_MQ = { get matches() { return narrow; } };
function openSpawnModal() {}
function go() {}
function closeDetail() {}
`;

const ctx = {};
new Function(
  "exports", "document", "el", "api", "list", "meshCache", "sessionGroupByMesh",
  "location", "sessionTabHistory",
  stubs + capLine[0] + "\n" + titleLine[0] + "\n"
  + slice("byLineage") + slice("sessionMeshGroup") + slice("sessMeshes")
  + slice("railMeshTags") + slice("sessHandles") + slice("handleTag")
  + slice("shortenPath") + slice("cwdSplit") + slice("cwdShort")
  + slice("cwdLine") + slice("railCwdLine")
  + slice("profileHarnessLabel") + slice("railMetaText")
  + slice("sessionTabbedNames") + slice("sessionTabbedSet")
  + slice("railTabMarkIn") + slice("dropRailTabMark") + slice("syncSessionTabMarks")
  + slice("refreshSessions") + slice("openSession")
  + `
Object.assign(exports, {
  refresh: refreshSessions,
  sync: syncSessionTabMarks,
  markTitle: SESSION_TAB_MARK_TITLE,
});`)(ctx, document, el, api, list, [], true, { hash: "" },
      { names: () => tabs.slice() });
/* The list the tab bar's history would hold. Mutated from here, because the
   generated code is handed the reader — assigning from inside it would write
   a different `tabs` than the one this closure reads. */
ctx.setTabs = (names) => { tabs = names.slice(); };

/* A second sandbox holding the real renderSessionTabs and the functions it
   calls before it reaches for the tab bar. The bar itself is absent here
   (`$` answers the rail list for every id), which is exactly the case that
   matters: the rail's marks must be repainted BEFORE the function gives up on
   a page that has no tab bar, or a harness — or a phone layout without the
   bar — would keep the stale marks. */
function makeTabRenderer() {
  const renderer = {};
  /* The list the rendered bar would show. A holder object, not a local: the
     generated renderer reads `tabs` from its own scope, and this closure has
     to be the one that writes it. */
  const state = { tabs: [] };
  new Function(
    "exports", "document", "el", "$", "sessionTabHistory", "state", "list",
    /* `$` is the one stub this sandbox supplies differently: the rail's list is
       answered and the tab bar is not, so renderSessionTabs runs its repaint
       and then finds no bar. Strip the shared `$` so the parameter stands. */
    stubs.replace(/^function \$\(id\) \{[^\n]*\n/m, "")
    + capLine[0] + "\n" + titleLine[0] + "\n"
    + slice("sessionTabbedNames") + slice("sessionTabbedSet")
    + slice("railTabMarkIn") + slice("dropRailTabMark") + slice("syncSessionTabMarks")
    + slice("renderSessionTabs")
    + `
Object.assign(exports, { render: renderSessionTabs });`)(renderer, document, el,
      (id) => (id === "session-tabs" ? null : list),
      { names: () => state.tabs.slice() }, state, list);
  renderer.setTabs = (names) => { state.tabs = names.slice(); };
  return renderer;
}

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}
/* A predicate with the text it judged, for the stylesheet checks below: the
   failing line has to carry the rule body, or the message says only "false". */
function must(what, cond, detail) {
  if (!cond) {
    console.error(`FAIL ${what}${detail ? "\n  " + detail : ""}`);
    failures++;
  }
}
const rowOf = (name) => list.kids.find((r) => r.dataset && r.dataset.name === name);
const headOf = (name) => {
  const row = rowOf(name);
  return row ? row.querySelector(".rail-head") : null;
};
const marksIn = (name) => (headOf(name) ? headOf(name).querySelectorAll(".rail-tab-mark") : []);
const marked = (name) => !!(rowOf(name) && rowOf(name).classList.contains("rail-tab"));

(async () => {
  served = { sessions: [
    { name: "s1", status: "busy", role: "worker", profile: "p", parent: null },
    { name: "s2", status: "idle", role: "worker", profile: "p", parent: null },
    { name: "s3", status: "idle", role: "reviewer", profile: "p", parent: null },
  ] };
  ctx.setTabs(["s1", "s3"]);
  await ctx.refresh();

  /* ---- 1. the mark follows the tab list, and only the tab list --------- */
  check("every session still gets a row",
        list.kids.filter((r) => r.dataset.name).map((r) => r.dataset.name),
        ["s1", "s2", "s3"]);
  check("the tabbed rows wear the class",
        [marked("s1"), marked("s2"), marked("s3")], [true, false, true]);
  check("...and carry exactly one mark on the name line",
        [marksIn("s1").length, marksIn("s2").length, marksIn("s3").length],
        [1, 0, 1]);
  check("the mark says what it means on hover",
        marksIn("s1")[0].title, ctx.markTitle);
  check("...and wears the glyph, not an empty span",
        marksIn("s1")[0].text, "▭");

  /* ---- 2. it does not cost the card a line -----------------------------
     The row's direct children ARE its lines (raillayout_check owns the
     budget). A tabbed row and an untabbed one must draw the same ones. */
  const linesOf = (name) => rowOf(name).kids.map((k) => k.className);
  /* The status classes differ by design (the dot carries each session's own
     state); what has to match is the lines, so the dot is read by its shape. */
  check("a tabbed row draws the same lines as an untabbed one",
        linesOf("s1").map((c) => c.split(" ")[0]),
        linesOf("s2").map((c) => c.split(" ")[0]));
  check("...and the mark is INSIDE the name line, not loose on the row",
        headOf("s1").querySelectorAll(".rail-tab-mark").length, 1);
  check("the mark is the last pill on the name line, after the identity pills",
        headOf("s1").kids[headOf("s1").kids.length - 1].className, "rail-tab-mark");

  /* ---- 3. the list changing repaints the rows already on screen --------
     No poll runs between these calls: this is what opening or closing a tab
     does (renderSessionTabs calls the same function). */
  ctx.setTabs(["s1"]);
  ctx.sync();
  check("closing a tab drops the class in place",
        [marked("s1"), marked("s3")], [true, false]);
  check("...and removes the mark from the name line",
        [marksIn("s1").length, marksIn("s3").length], [1, 0]);

  ctx.setTabs(["s1", "s2", "s3"]);
  ctx.sync();
  check("opening tabs adds the mark in place",
        [marked("s2"), marked("s3"), marksIn("s2").length, marksIn("s3").length],
        [true, true, 1, 1]);
  ctx.sync();
  check("a second repaint with the same list does not stack a second mark",
        marksIn("s2").length, 1);

  /* ---- 3b. the tab bar's own render IS one of those paths --------------
     Every tab open, close and pin goes through renderSessionTabs, so the
     repaint has to be wired there and not only callable from a test. Driven
     with no tab bar on the page: renderSessionTabs still has to have repainted
     the rail before it gives up on the missing bar. */
  const paint = makeTabRenderer();
  paint.setTabs(["s1"]);
  paint.render();
  check("rendering the tab bar repaints the rail's marks without a poll",
        [marked("s1"), marked("s2"), marked("s3")], [true, false, false]);
  paint.setTabs([]);
  paint.render();
  check("...and clears them the same way",
        [marked("s1"), marksIn("s1").length], [false, 0]);

  /* ---- 4. a poll rebuilds a row whose tab state changed ----------------
     The row is reused when its signature matches, so the tab state has to be
     part of that signature or a repaint of unchanged records would keep the
     card the last list drew. */
  ctx.setTabs(["s2"]);
  await ctx.refresh();
  check("the poll after a tab change draws the new list",
        [marked("s1"), marked("s2"), marked("s3")], [false, true, false]);
  check("...with the mark on exactly the right row",
        [marksIn("s1").length, marksIn("s2").length], [0, 1]);

  ctx.setTabs([]);
  await ctx.refresh();
  check("no tabs leaves no mark anywhere",
        list.kids.filter((r) => r.dataset.name).map((n) => marksIn(n.dataset.name).length),
        [0, 0, 0]);

  /* ---- 5. the stylesheet paints it, on every density ------------------- */
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const rule = (sel) => (plain.match(new RegExp(
    sel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\s*\\{([^}]*)\\}")) || [])[1] || "";

  const markRule = rule("#session-list li.sess-card.rail-tab");
  must("the mark has a rule of its own", !!markRule, "no rule for .rail-tab");
  must("...making the card the containing block for its bar",
       /position:\s*relative/.test(markRule), markRule.trim());

  /* The bar is an absolutely positioned pseudo-element, OUT of the card's own
     shadow. Composing another inset layer onto the five rules that already
     write the card's box-shadow left a transparent layer in the computed
     shadow of every row, which railcards_browser.cjs caught by comparing a
     flashed child's ring against a flashed root's. So this checks the negative
     as well: none of those rules may name the mark. */
  const barRule = rule("#session-list li.sess-card.rail-tab::after");
  must("the bar has a rule of its own", !!barRule, "no rule for .rail-tab::after");
  must("...is out of the flow, so the card keeps its box",
       /position:\s*absolute/.test(barRule), barRule.trim());
  must("...paints on the TRAILING edge, away from .active's leading bar",
       /right:\s*0/.test(barRule) && !/left:\s*0/.test(barRule), barRule.trim());
  must("...3px wide, the weight of the active mark's bar",
       /width:\s*3px/.test(barRule), barRule.trim());
  must("the card's own shadow rules are left alone",
       !/rail-tab-mark/.test(rule("#session-list li.sess-card"))
       && !/rail-tab-mark/.test(rule("#session-list .sess-card.active:not(.goto-flash)")),
       "a shadow rule still names the tab mark");

  /* Placed away from the marks it shares a card with: `.active` owns the
     leading edge in the accent blue, the lineage mark owns a 2px leading bar
     in purple. A third mark on that edge would be told apart by hue alone. */
  const active = rule("#session-list .sess-card.active:not(.goto-flash)");
  must("the active mark still owns the leading edge",
       /inset\s+3px\s+0\s+0\s+#58a6ff/i.test(active), active.trim());
  must("the tab mark is not the active mark's bar",
       !/inset\s+3px\s+0\s+0\s+#58a6ff/i.test(markRule), markRule.trim());

  /* The pill itself: a rule, not a bare span, and one that does not grow the
     line it sits on. */
  const pillRule = rule("#session-list li.sess-card.rail-tab .rail-tab-mark");
  must("the pill has a rule", !!pillRule, "no rule for .rail-tab-mark");
  must("...never shrinks to nothing", /flex:\s*none/.test(pillRule), pillRule.trim());
  must("...and never wraps", /white-space:\s*nowrap/.test(pillRule), pillRule.trim());

  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("railtabmark_check: all checks passed");
})();
