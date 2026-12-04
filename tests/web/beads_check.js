/* The Beads page and the rail's beads block: the board drawn against the
   fleet. Four things must hold: the status filter defaults to what is still
   to do and the session filter follows the daemon's tags (not the assignee
   column alone); rows sort by what is being worked, then priority, then
   recency; an issue row links its id to the detail route and each tagged
   session to its terminal, with the match reason in the title; and the
   rail's block says why a board is unreadable, offers the create form only
   to a live session with no linked issue, and shows a running wind-down.
   And a fifth: the issue's detail pane hands back the rounds written up for
   it, labelled by the session that wrote them -- the reader there is looking
   at a closed issue whose session is gone, so the session is the half of the
   row that is news.
   And a sixth: the pane says where the issue sits in the family -- its
   ancestors and its subtree. The daemon reads them from the issue's own
   parent-child edges and sends them with /api/beads/<id>, because the listing
   the page holds is paged and filtered and would name a parent or a child only
   when it happened to load that row (claunch-3hubh).
   Slice the real functions out of app.js and drive them against a stub
   DOM. */
// Stamps are shown in the reader's zone (localStamp, claunch-ox5qs); pin it
// so the expected strings below do not depend on the machine running this.
process.env.TZ = "Asia/Seoul";
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error("unbalanced " + name);
}
/* A one-line `const` from app.js, so the rail's fold limit is the app's and
   not a number retyped here. */
function constLine(name) {
  const m = src.match(new RegExp(`^const ${name} = .*$`, "m"));
  if (!m) throw new Error("missing const " + name);
  return m[0] + "\n";
}

/* ---- stub DOM ---------------------------------------------------------- */
function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), handlers: {}, dataset: {},
    value: "", disabled: false, placeholder: "", title: "", href: "", type: "",
    appendChild(c) { this.kids.push(c); return c; },
    addEventListener(k, fn) { (this.handlers[k] ||= []).push(fn); },
    fire(k, ev) { for (const fn of this.handlers[k] || []) fn(ev || {}); },
    get textContent() { return this.text; },
    set textContent(v) { this.text = String(v); },
    get className() { return [...this.classes].join(" "); },
    set className(v) { this.classes = new Set(String(v).split(/\s+/).filter(Boolean)); },
    get classList() {
      const self = this;
      return {
        add: (...cs) => cs.forEach((c) => self.classes.add(c)),
        contains: (c) => self.classes.has(c),
        toggle: (c, on) => { on ? self.classes.add(c) : self.classes.delete(c); },
      };
    },
    all() {
      const out = [this];
      for (const k of this.kids) out.push(...k.all());
      return out;
    },
    find(cls) { return this.all().filter((n) => n.classes.has(cls)); },
  };
  return n;
}
const document = { createElement: (t) => node(t) };
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

const stubs = `
let beadsFocus = "";
let beadsDetail = null;
let beadsSection = "board";
function setDetail(d) { beadsDetail = d; }
function setFocus(f) { beadsFocus = f; }
function setSection(s) { beadsSection = s; }
let sessBeadsBox = null;
let sessionsCache = [];
let beadsCache = null;
function setBoards(b) { beadsCache = b; }
const gone = [];
function go(h) { gone.push(h); }
function stopBeadsPoll() {}
/* A floating report row asks for a window instead of navigating
   (claunch-az237.22). The window itself is floatpane_check's, so here the
   call and its two arguments are the whole subject. */
const floatCalls = [];
function openReportFloat(src, label) { floatCalls.push([src, label]); return null; }
let panesClosed = 0;
async function api() { return { ok: true, json: async () => ({}) }; }
function refreshSession() {}
/* The page's base path. Real in app.js (derived from location.pathname);
   settable here because the whole point of the report link is that it must
   survive being served under a relay tunnel's "/t/<backend>/" prefix. */
let BASE = "/";
function setBase(b) { BASE = b; }
`;

const ctx = {};
new Function(
  "exports", "document", "el",
  stubs
  + "const BEADS_STATUSES = " + JSON.stringify(["open", "in_ready", "in_progress", "in_review", "blocked", "closed"]) + ";\n"
  + "const BEADS_ACTIVE = new Set([\"open\", \"in_ready\", \"in_progress\", \"in_review\", \"blocked\"]);\n"
  + slice("beadsFilterIssues") + slice("beadsSortIssues")
  + slice("beadsStatusBadge") + slice("beadsPriBadge") + slice("beadsIssueRow")
  + slice("beadsBoardLabel") + slice("beadsBoardWhere")
  + slice("beadsNameOfRoot") + slice("sessBeadsBoardLine")
  + constLine("SESS_FOLD_ROWS") + constLine("sessFoldOpen")
  + slice("sessFold")
  + slice("localStamp") + slice("sessBeads") + slice("sessBeadsCreate")
  + slice("sessBeadsCreateForm") + slice("sessBeadsFiledNote")
  + slice("url")
  + slice("reportLabel") + slice("sessReports") + slice("sessReportRow")
  + slice("fmtReportSize") + slice("reportWhen")
  + slice("beadsHierarchy") + slice("beadsRelationBlock")
  + slice("beadsHierarchyBlock") + slice("countFamily") + slice("beadsListingFamily")
  // The pane's own two sections: the issue's target workspace, and the two
  // ways to start a session on it. beadsworkspace_check.js is what pins their
  // behaviour; they are here because the pane calls them.
  + slice("beadsStripMeta") + slice("beadsWorkspaceBlock") + slice("beadsStartBlock")
  + slice("beadsDetailPane")
  + slice("beadsPageTabs")
  + `
Object.assign(exports, {
  filter: beadsFilterIssues, sort: beadsSortIssues, row: beadsIssueRow,
  rail: sessBeads, reports: sessReports, pane: beadsDetailPane,
  tabs: beadsPageTabs, filedNote: sessBeadsFiledNote, setDetail, setFocus, setSection, setBoards, gone, setBase,
  floats: () => floatCalls.slice(),
  closed: () => panesClosed,
  closePane: () => { panesClosed += 1; },
});`)(ctx, document, el);

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

for (const field of ["priority", "title", "created_at", "updated_at"]) {
  const values = field === "priority" ? [1, 2, 3] : ["a", "b", "c"];
  const issues = [2, 0, 1].map((n) => ({ id: String(n), [field]: values[n] }));
  check(field + " ascending", ctx.sort(issues, field, "asc").map((i) => i.id), ["0", "1", "2"]);
  check(field + " descending", ctx.sort(issues, field, "desc").map((i) => i.id), ["2", "1", "0"]);
}
ctx.setDetail({ issue: { id: "linked" }, sessions: [{ name: "ended session", status: "exited" }] });
check("detail links ended session", ctx.pane().find("beads-sess")[0].href, "#/s/ended%20session");
check("detail explains resume", ctx.pane().find("wf-note").some((n) => n.text.includes("original path")), true);
ctx.setDetail(null);

/* ---- the merged page -------------------------------------------------- */
let tabs = ctx.tabs();
check("the combined page names all four readings", tabs.kids.map((n) => n.text),
      ["Board", "Queues", "보류된 착지", "Reports"]);
check("each reading has its Beads route", tabs.kids.map((n) => n.href),
      ["#/beads", "#/beads/queues", "#/beads/held", "#/beads/reports"]);
check("the board reading starts selected", tabs.kids.map((n) => n.classes.has("on")),
      [true, false, false, false]);
ctx.setSection("reports");
tabs = ctx.tabs();
check("the reports reading becomes selected", tabs.kids.map((n) => n.classes.has("on")),
      [false, false, false, true]);

/* ---- filters ---------------------------------------------------------- */
const issues = [
  { id: "a", assignee: "s1", status: "open", priority: 3, updated_at: "2026-01-01", sessions: [{ name: "s1", via: ["assignee"], status: "idle" }] },
  { id: "b", status: "in_progress", priority: 2, updated_at: "2026-01-02", sessions: [{ name: "s2", via: ["link"], status: "busy" }] },
  { id: "c", status: "closed", priority: 1, updated_at: "2026-01-03", sessions: [{ name: "s1", via: ["created_by"], status: "idle" }] },
  { id: "d", status: "in_progress", priority: 1, updated_at: "2026-01-04", sessions: [] },
  { id: "e", status: "in_ready", priority: 1, updated_at: "2026-01-05", sessions: [] },
];
check("active hides closed", ctx.filter(issues, "active", "").map((i) => i.id), ["a", "b", "d", "e"]);
check("all shows everything", ctx.filter(issues, "all", "").map((i) => i.id), ["a", "b", "c", "d", "e"]);
check("one status", ctx.filter(issues, "closed", "").map((i) => i.id), ["c"]);
check("in_ready is independently filterable", ctx.filter(issues, "in_ready", "").map((i) => i.id), ["e"]);
check("assignee filter excludes issues merely created by the session",
      ctx.filter(issues, "all", "s1").map((i) => i.id), ["a"]);
check("session filter + status", ctx.filter(issues, "active", "s1").map((i) => i.id), ["a"]);
check("priority filter narrows to one rank",
      ctx.filter(issues, "all", "", 1).map((i) => i.id), ["c", "d", "e"]);
check("priority filter + status", ctx.filter(issues, "active", "", 1).map((i) => i.id), ["d", "e"]);
check("null priority is every priority, so older callers change nothing",
      ctx.filter(issues, "all", "", null).map((i) => i.id), ["a", "b", "c", "d", "e"]);

/* ---- order ------------------------------------------------------------- */
check("worked first, then priority, then recency",
      ctx.sort(issues).map((i) => i.id), ["d", "b", "e", "a", "c"]);

/* ---- a row ------------------------------------------------------------- */
const row = ctx.row(issues[1]);
const id = row.find("beads-id")[0];
check("id links to the detail route", id.href, "#/beads/b");
check("status badge", row.find("beads-status")[0].text, "in_progress");
check("the priority badge carries its rank as a class, so P2 and P3 differ by color",
      [row.find("beads-pri")[0].text, row.find("beads-pri")[0].classes.has("p2")],
      ["P2", true]);
const tag = row.find("beads-sess")[0];
check("session tag links to the terminal", tag.href, "#/s/s2");
check("session tag carries state and reason", [tag.classes.has("busy"), tag.title],
      [true, "s2 (busy) — link"]);
const compact = ctx.row({ ...issues[1], assignee: "s2", via: ["link", "assignee"] }, { compact: true });
check("compact rows have no session column", compact.find("beads-sessions").length, 0);
check("compact rows say why they matched",
      compact.find("beads-bits")[0].text, "→ s2  via link, assignee");

/* ---- the rail block --------------------------------------------------- */
function railOf(session, beads) { return ctx.rail({ session, beads }); }

let box = railOf({ name: "s1", status: "idle" }, { error: "no board: not a repository" });
check("an unreadable board says why", box.find("wf-note")[0].text, "no board: not a repository");
check("and offers no create form", box.find("sess-beads-create").length, 0);

box = railOf({ name: "s1", status: "idle" }, { issue: null, issues: [] });
check("no issue: a note and the create form",
      [box.find("wf-note")[0].text, box.find("sess-beads-create").length],
      ["no issue on the board names this session", 1]);
check("the create form is hoisted per session",
      railOf({ name: "s1", status: "idle" }, { issues: [] }).find("sess-beads-create")[0]
        === box.find("sess-beads-create")[0], true);
check("but rebuilt for another session",
      railOf({ name: "s2", status: "idle" }, { issues: [] }).find("sess-beads-create")[0]
        !== box.find("sess-beads-create")[0], true);

box = railOf({ name: "s1", status: "idle" },
             { issue: "b", issues: [{ ...issues[1], via: ["link"] }] });
check("a linked issue: rows, and the form still offered -- it queues",
      [box.find("beads-row").length, box.find("sess-beads-create").length], [1, 1]);
check("which the form says: it queues behind the issue the session is on",
      box.find("sess-beads-create")[0].kids[0].placeholder,
      "queue an issue for this session — title");
check("the form carries a priority and a details box, and says it assigns",
      [box.find("sess-beads-create-pri").length,
       box.find("sess-beads-create-details").length,
       box.find("sess-beads-create")[0].kids.find((k) => k.tag === "button").text],
      [1, 1, "Create & assign"]);
check("the answer line names the issue, where it went, and whether the session was told",
      [ctx.filedNote("s1", { issue: "t-1", primary: true, notified: true }),
       ctx.filedNote("s1", { issue: "t-2", primary: false, notified: false })],
      ["t-1 filed by user, assigned as s1's issue · notice queued to the session",
       "t-2 filed by user, assigned on s1's queue · no notice sent"]);
check("the heading counts", box.kids[0].text, "Beads (1)");

/* A session that a dozen issues name is a long list in a rail read for one
   fact at a time, so the rows fold (sessFold, claunch-r9s3j). The verbs --
   file an issue, open the board -- stay outside the fold. */
box = railOf({ name: "s1", status: "idle" },
             { issue: null, issues: Array.from({ length: 12 }, (_, i) => ({
               id: `i${i}`, title: `issue ${i}`, status: "open", priority: 2,
             })) });
check("a long issue list folds", box.find("sess-fold").length, 1);
check("with every issue still behind the fold", box.find("beads-row").length, 12);
check("the toggle counts them",
      box.find("sess-fold-toggle")[0].text, "Show all 12 issues");
check("the create form stays outside the fold",
      box.find("sess-fold")[0].find("sess-beads-create").length, 0);
check("and so does the way to the board",
      box.find("sess-fold")[0].kids.some((k) => k.text === "Open board"), false);

box = railOf({ name: "s1", status: "exited" }, { issues: [] });
check("an exited session gets no create form", box.find("sess-beads-create").length, 0);

box = railOf({ name: "s1", status: "busy" },
             { issue: "b", issues: [],
               winddown: { since: "2026-08-25T18:00:00+09:00", grace: 120, issues: ["b"] } });
check("a running wind-down is said, with what was asked",
      box.find("wf-warning")[0].text.startsWith("winding down since 2026-08-25 18:00:00 — asked to settle b;"),
      true);
check("and how to cut it short", box.find("wf-warning")[0].text.includes("Kill again to stop now"), true);

/* the Open board button goes through the router, filtered to this session */
const open = box.find("wf-btn").find((b) => b.text === "Open board");
open.handlers.click[0]();
check("open board routes to the page", ctx.gone, ["#/beads"]);

/* ---- the issue detail pane: where it sits in the family ---------------- */
/* The edges are the board's, not the issue payload's -- `from` is the child,
   which is the direction `br dep add <child> <parent>` stores. */
const FAM = [
  { id: "epic", title: "the epic", status: "open", priority: 1 },
  { id: "kid", title: "the child", status: "in_progress", priority: 2 },
  { id: "other", title: "unrelated", status: "open", priority: 3 },
];
const FAM_DEPS = [{ from: "kid", to: "epic", type: "parent-child" }];
ctx.setBoards({ boards: [{ root: "/repo", issues: FAM, deps: FAM_DEPS }] });

ctx.setFocus("epic");
ctx.setDetail({ issue: { id: "epic", title: "the epic", comments: [] } });
let fam = ctx.pane().find("beads-detail-rel")[0];
check("a parent's pane lists the children the issue payload cannot name",
      fam.find("beads-rel-link").map((a) => a.text), ["kid"]);
check("the children are counted and linked",
      [fam.find("beads-rel-label")[0].text, fam.find("beads-rel-link")[0].href],
      ["children (1)", "#/beads/kid"]);

ctx.setFocus("kid");
ctx.setDetail({ issue: { id: "kid", title: "the child", comments: [] } });
fam = ctx.pane().find("beads-detail-rel")[0];
check("a child's pane names its parent, with the parent's own state",
      [fam.find("beads-rel-label")[0].text, fam.find("beads-rel-link")[0].text,
       fam.find("beads-status")[0].text], ["parent", "epic", "open"]);

/* ---- the family the daemon read for this issue ------------------------- */
/* /api/beads/<id> carries `hierarchy`, and the pane draws that instead of
   the listing's rows: a listing is paged and filtered, so the parent and the
   children of the opened issue are usually on some other page -- a family
   drawn from those rows was drawn almost never (claunch-3hubh). The listing
   here holds the issue ALONE, so a pane that still read it would show no
   family at all. */
ctx.setBoards({ boards: [{ root: "/repo",
  issues: [{ id: "kid", title: "the child", status: "open", priority: 2 }],
  deps: [] }] });
ctx.setFocus("kid");
ctx.setDetail({
  issue: { id: "kid", title: "the child", comments: [] },
  hierarchy: {
    ancestors: [{ id: "epic", title: "the epic", status: "open", priority: 1 }],
    children: [],
  },
});
fam = ctx.pane().find("beads-detail-rel")[0];
check("the family comes from the detail payload, not from the paged listing",
      fam.find("beads-rel-link").map((a) => a.text), ["epic", "kid"]);
check("the ancestor is labelled, the issue itself is marked and not a link",
      [fam.find("beads-rel-label").map((n) => n.text),
       fam.find("beads-rel-self").length,
       fam.find("beads-rel-row").slice(-1)[0].find("a").length],
      [["parent", "this issue"], 1, 0]);

/* A subtree: both directions in the same box, each level indented one step
   further. The count on the first child row is the whole subtree's, because
   that is what the reader is being told is there. */
ctx.setDetail({
  issue: { id: "kid", title: "the child", comments: [] },
  hierarchy: {
    ancestors: [{ id: "epic", title: "the epic", status: "open" },
                { id: "mid", title: "the middle", status: "in_progress" }],
    children: [
      { id: "a", title: "A", status: "open", children: [
        { id: "a1", title: "A1", status: "closed", children: [] }] },
      { id: "b", title: "B", status: "blocked", children: [] },
    ],
  },
});
fam = ctx.pane().find("beads-detail-rel")[0];
check("ancestors, the issue, then the subtree, in that order",
      fam.find("beads-rel-link").map((a) => a.text),
      ["epic", "mid", "kid", "a", "a1", "b"]);
check("the first child row counts the whole subtree",
      fam.find("beads-rel-label").map((n) => n.text),
      ["", "parent", "this issue", "descendants (3)", "", ""]);
check("each level is indented one step further",
      fam.find("beads-rel-row").map(
        (r) => [...r.classes].find((c) => c.startsWith("beads-rel-d"))),
      ["beads-rel-d0", "beads-rel-d1", "beads-rel-d2", "beads-rel-d3",
       "beads-rel-d4", "beads-rel-d3"]);

/* An issue whose payload says it has no family gets no box, the same as one
   the listing could not place. */
ctx.setDetail({ issue: { id: "kid", title: "the child", comments: [] },
                hierarchy: { ancestors: [], children: [] } });
check("an empty family from the daemon draws no box",
      ctx.pane().find("beads-detail-rel").length, 0);

/* Most issues are related to nothing. The pane must not spend a box saying so,
   and it must not break when the listing has not arrived yet -- the detail
   fetch and the listing go out together, so on the very first draw of a
   direct #/beads/<id> link there is no board to read. */
ctx.setFocus("other");
ctx.setDetail({ issue: { id: "other", title: "unrelated", comments: [] } });
check("an issue with no family gets no family box",
      ctx.pane().find("beads-detail-rel").length, 0);

ctx.setBoards(null);
ctx.setFocus("kid");
ctx.setDetail({ issue: { id: "kid", title: "the child", comments: [] } });
check("and neither does one whose board listing has not arrived yet",
      ctx.pane().find("beads-detail-rel").length, 0);

/* The other side of that: the daemon's family needs no board at all, so a
   direct #/beads/<id> link -- opened before any listing has arrived, or with
   the issue filtered off the page -- still shows where the issue sits. */
ctx.setDetail({ issue: { id: "kid", title: "the child", comments: [] },
                hierarchy: { ancestors: [{ id: "epic", title: "the epic",
                                          status: "open" }],
                             children: [] } });
check("a direct link draws the family with no board listing at all",
      ctx.pane().find("beads-detail-rel")[0].find("beads-rel-link")
        .map((a) => a.text), ["epic", "kid"]);

/* The family goes between the facts and the description, which keeps it clear
   of the Reports block below -- that block is the only route to a report whose
   session is gone, so nothing may be inserted on top of it. */
ctx.setBoards({ boards: [{ root: "/repo", issues: FAM, deps: FAM_DEPS }] });
// A report row of this block's own, so the ordering check does not reach
// into the Reports block below for its fixture.
ctx.setDetail({ issue: { id: "kid", title: "the child", description: "why",
                         comments: [] },
                reports: [{ file: "r.html", session: "s1", issue: "kid",
                            at: "2026-08-26T05:13:22Z", size: 10,
                            url: "/api/sessions/s1/reports/r.html" }] });
const order = ctx.pane().kids.map((k) => [...k.classes][0] || k.tag);
check("family, then description, then the rounds written up for it",
      [order.indexOf("beads-detail-rel") < order.indexOf("beads-desc"),
       order.indexOf("beads-desc") < order.indexOf("sess-reports")],
      [true, true]);

/* ---- the issue detail pane: the rounds written up for this issue -------- */
ctx.setFocus("claunch-j31");

const ROWS = [
  { file: "20260826T051322Z-claunch-j31.html", session: "s121",
    at: "2026-08-26T05:13:22Z", issue: "claunch-j31", size: 19591,
    url: "/api/sessions/s121/reports/20260826T051322Z-claunch-j31.html" },
  { file: "20260825T090000Z-claunch-j31.html", session: "s99",
    at: "2026-08-25T09:00:00Z", issue: "claunch-j31", size: 4200,
    url: "/api/sessions/s99/reports/20260825T090000Z-claunch-j31.html" },
];

ctx.setDetail({ issue: { id: "claunch-j31", title: "the round", comments: [] },
                reports: ROWS });
let pane = ctx.pane();
let links = pane.find("sess-report-link");
check("the pane lists every round written for the issue", links.length, 2);
check("labelled by the session, not by the issue the page already names",
      links.map((a) => a.find("sess-report-name")[0].text), ["s121", "s99"]);
check("each link opens the served page in its own tab",
      [links[0].href, links[0].target, links[0].rel],
      [ROWS[0].url, "_blank", "noopener"]);

/* And it opens where the page is actually being served from. The daemon hands
   back its own absolute path ("/api/sessions/<s>/reports/<f>"), which is the
   right answer for a daemon that cannot know how it was reached -- resolving
   it is the browser's half, and this link skipped it. (Of the 23 `.href =`
   assignments in app.js these two were the only ones handed a daemon path;
   that is not the same claim as "the only such link on the page" --
   setAttribute("href", ...) is outside that sweep's shape and mdLink() is
   exactly that, which is claunch-xntk.) Through a relay tunnel the dashboard
   sits under "/t/<backend>/",
   so an unresolved href walks out of the tunnel and lands on the relay's own
   404: measured at 404 for the bare path against 302-to-login for the same
   path under the prefix (claunch-krw1). Hence the same row, drawn twice. */
check("served from the daemon's own root, the link is the path it gave",
      links[0].href, ROWS[0].url);
ctx.setBase("/t/box/");
check("served through a relay tunnel, the link keeps the tunnel prefix",
      ctx.pane().find("sess-report-link")[0].href,
      "/t/box/api/sessions/s121/reports/20260826T051322Z-claunch-j31.html");
ctx.setBase("/");

/* The row IS the link. It used to be a div holding a four-character anchor,
   which is a small thing to hit and an easy one to miss in a pane that goes
   on to stack comment blocks under it. */
check("the whole row is the anchor, not a word inside it",
      [links[0].tag, links[0].classes.has("sess-report")], ["a", true]);
check("and it says what it is, for a reader who has not met one of these",
      links[0].title, "the round s121 wrote up for this issue");

/* The heading. An h4 now, matching Comments beside it -- the two are sections
   of one pane and used to be drawn at two different levels (h3 vs h4). The
   weight this block needs is carried by the card, not by the heading. */
const head = pane.find("sess-reports-head")[0];
check("the heading sits at the level of the section beside it", head.tag, "h4");
check("and still counts what is in the block",
      [head.find("sess-reports-name")[0].text, head.find("sess-reports-count")[0].text],
      ["Round reports", "2"]);
check("Comments is drawn at that same level",
      pane.all().filter((n) => n.tag === "h4" && n.text.startsWith("Comments")).length, 1);

/* And the third: the issue's own text, which had no heading at all, so a
   reader scrolling in landed in prose with nothing naming it. All three are
   drawn by one rule now -- that is the half of this the card cannot do. */
ctx.setDetail({ issue: { id: "claunch-j31", title: "the round", comments: [],
                         description: "what the round was for." },
                reports: ROWS });
const withDesc = ctx.pane();
const headings = withDesc.kids.filter((k) => k.tag === "h4").map((k) => k.text);
check("the description gets a heading like its neighbours",
      headings.includes("Description"), true);
check("and the pane's three sections are the three headings, in reading order",
      [headings[0], headings[headings.length - 1].startsWith("Comments")],
      ["Description", true]);
/* The order the family block above depends on: its own check places itself
   against beads-desc, so the heading must go before the text, not after it. */
const descOrder = withDesc.kids.map((k) => [...k.classes][0] || k.tag);
check("the heading precedes the text it names",
      descOrder.indexOf("h4") < descOrder.indexOf("beads-desc"), true);
check("and the rounds still come after the description",
      descOrder.indexOf("beads-desc") < descOrder.indexOf("sess-reports"), true);

/* Neither half of a row says what a row is, so the block says it once. */
const what = pane.find("sess-reports-what")[0].text;
check("the block says what these pages are, and that they open elsewhere",
      [what.includes("write-up"), what.includes("own tab")], [true, true]);

/* The size a person reads, not the one the filesystem knows. */
check("the size is said in KB, never as raw bytes",
      [links[0].find("sess-report-bits")[0].text.includes("19 KB"),
       links[0].find("sess-report-bits")[0].text.includes("19591")],
      [true, false]);
check("and the stamp says which zone it is in",
      links[0].find("sess-report-bits")[0].text.startsWith("2026-08-26 05:13:22 UTC"),
      true);

/* This block is the pane's own child and its first class is its name: an
   order check above reads exactly that to place it against the description
   and the family block. Wrapping it in a card div would break that silently,
   so it is pinned here, where the wrapping would be done. */
const mine = pane.kids.filter((k) => [...k.classes][0] === "sess-reports");
check("the block stays a direct child of the pane, named by its first class",
      mine.length, 1);

/* A second session's report for the same issue is the case the by-session
   index could not answer at all -- both must be reachable from here. */
check("rounds from different sessions both survive to the pane",
      links.map((a) => a.find("sess-report-name")[0].text).sort(), ["s121", "s99"]);

ctx.setDetail({ issue: { id: "claunch-j31", title: "the round", comments: [] },
                reports: [] });
check("an issue nobody wrote up shows no empty Reports box",
      ctx.pane().find("sess-reports").length, 0);

ctx.setDetail({ issue: { id: "claunch-j31", title: "t", comments: [] } });
check("an older payload with no reports field does not break the pane",
      ctx.pane().find("sess-reports").length, 0);

/* The rail keeps its own label: there the session is the heading, so the
   issue is what tells two rounds apart. Everything else about the block is
   the same object -- one function draws both, and a change that improved only
   one screen is the thing this check exists to catch. */
const railBox = ctx.reports(ROWS);
check("the rail labels the same rows by issue",
      railBox.find("sess-report-name").map((a) => a.text),
      ["claunch-j31", "claunch-j31"]);
check("the rail gets the same card, heading and all",
      [railBox.classes.has("sess-reports"),
       railBox.find("sess-reports-head")[0].tag,
       railBox.find("sess-reports-count")[0].text],
      [true, "h4", "2"]);
check("the rail gets the same readable size",
      railBox.find("sess-report-bits")[0].text.includes("19 KB"), true);
check("and its sentence is the one for a page that already names the session",
      railBox.find("sess-reports-what")[0].text.includes("this session left"), true);

/* ---- a row inside a floating window (claunch-az237.22) ------------------
   The same block, one branch further: the reader is standing in a window, so
   a report opens in another one over it rather than leaving the session for
   a tab. The row is a press, and what it asks for is the same page and label
   the docked row links to. */
const floatBox = ctx.reports(ROWS, { float: true });
const floatRows = floatBox.find("sess-report-link");
check("floating, every row is a button",
      floatRows.map((r) => [r.tag, r.type]),
      [["button", "button"], ["button", "button"]]);
check("...with no navigation of its own to fire twice",
      floatRows.map((r) => [r.href || "", r.target || ""]),
      [["", ""], ["", ""]]);
check("...and it keeps the docked row's look",
      floatRows.every((r) => r.classes.has("sess-report")), true);
floatRows[0].fire("click");
check("a press asks for that page, labelled the way the row reads",
      ctx.floats(), [[ROWS[0].url, "claunch-j31"]]);
floatRows[1].fire("click");
check("...each row names its own page",
      ctx.floats().map((c) => c[0]), [ROWS[0].url, ROWS[1].url]);
check("docked rows stay anchors, so the same block still leaves for a tab",
      ctx.reports(ROWS).find("sess-report-link").map((r) => r.tag), ["a", "a"]);

/* ---- the pane inside a click's window (claunch-az237.22) ----------------
   The same component, drawn from the payload the window fetched instead of
   the page's globals. `embed` drops the blocks that read those globals: a
   window asked for issue X must not answer about whichever issue the board
   tab happens to have open. */
ctx.setDetail({ issue: { id: "page-issue", title: "page", comments: [] },
                workspaces: [{ name: "w", root: "/r" }], workspace: "w" });
const pagePane = ctx.pane();
check("the page's pane draws the workspace, the start form and the family",
      [pagePane.find("beads-detail-ws").length > 0,
       pagePane.find("beads-detail-start").length > 0], [true, true]);
const DETAIL = { issue: { id: "claunch-j31", title: "the round",
                          description: "the issue's own words", comments: [] },
                 reports: ROWS, root: "/r", board: "b" };
const embedded = ctx.pane("claunch-j31", DETAIL, { embed: true, onClose: ctx.closePane });
check("the window's pane drops the blocks that read the page's globals",
      [embedded.find("beads-detail-ws").length, embedded.find("beads-detail-start").length,
       embedded.find("beads-detail-rel").length, embedded.find("beads-related").length],
      [0, 0, 0, 0]);
check("...and draws what the issue itself says",
      [embedded.find("beads-detail-title")[0].text,
       embedded.find("beads-desc").length > 0],
      ["the round", true]);
check("its close button is the window's way out, not the page's route",
      !!embedded.find("sess-close")[0], true);
const before = ctx.closed();
embedded.find("sess-close")[0].fire("click");
check("...which calls the caller's onClose", ctx.closed() - before, 1);
const beforeFloats = ctx.floats().length;
const embeddedReports = embedded.find("sess-report-link");
check("the window's own report rows open windows too (same branch, one level in)",
      embeddedReports.map((r) => r.tag), ["button", "button"]);
embeddedReports[0].fire("click");
check("...and they carry the window's payload, not the page's",
      ctx.floats().length - beforeFloats, 1);

if (failures) process.exit(1);
console.log("beads_check ok");
