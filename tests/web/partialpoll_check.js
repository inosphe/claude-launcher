/* A roster answer that is not the whole fleet yet (claunch-fa83c.2).

   The successor binds its port before it restores the sessions the previous
   daemon was running (claunch-9akgh), so for a while after every restart
   `/api/sessions` answers with only the records it has read so far. The page
   read "not listed" as "ended": it dropped the running rows from its cache,
   and `forgetDeadSessions` threw away the parked terminal and the briefing
   of every session the answer did not hold. On a no-pty restart that meant
   the rail briefly said a window full of sessions had been killed.

   The roster now says the fact (`boot.phase`, and `partial` while it is not
   ready). What this file pins is what the page does with the flag, read off
   the shipped refreshSessions: a partial answer keeps the rows it does not
   list, keeps the parked state keyed by them, and says the boot is
   restoring; a ready answer goes back to dropping them, so a session that
   really ended still leaves. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  process.env.PARTIALPOLL_APP_JS || path.join(
    __dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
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
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* The rail's DOM is not this file's subject; a node that accepts everything
   the in-place redraw asks of it is enough. */
function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), dataset: {}, style: {},
    title: "", type: "", parentNode: null,
    get childNodes() { return n.kids; },
    appendChild(c) { return n.insertBefore(c, null); },
    insertBefore(c, ref) {
      if (c.parentNode) c.parentNode.removeChild(c);
      const at = ref ? n.kids.indexOf(ref) : -1;
      if (at < 0) n.kids.push(c); else n.kids.splice(at, 0, c);
      c.parentNode = n;
      return c;
    },
    removeChild(c) {
      const at = n.kids.indexOf(c);
      if (at >= 0) n.kids.splice(at, 1);
      c.parentNode = null;
      return c;
    },
    remove() { if (n.parentNode) n.parentNode.removeChild(n); },
    replaceWith(m) {
      const p = n.parentNode;
      if (!p) return;
      p.insertBefore(m, n);
      p.removeChild(n);
    },
    get firstElementChild() { return n.kids[0] || null; },
    append(...cs) { cs.forEach((c) => n.appendChild(c)); },
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    get textContent() { return n.text; },
    set textContent(v) { n.text = String(v); },
    get className() { return [...n.classes].join(" "); },
    set className(v) { n.classes = new Set(String(v).split(/\s+/).filter(Boolean)); },
    get innerHTML() { return ""; },
    set innerHTML(v) { n.kids.slice().forEach((c) => n.removeChild(c)); },
  };
  n.classList = {
    add: (...cs) => cs.forEach((c) => n.classes.add(c)),
    remove: (...cs) => cs.forEach((c) => n.classes.delete(c)),
    contains: (c) => n.classes.has(c),
    toggle: (c, on) => (on ? n.classes.add(c) : n.classes.delete(c)),
  };
  return n;
}
const document = { createElement: node, createDocumentFragment: () => node("#fragment") };
function el(tag, cls, text) {
  const n = node(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

const list = node("ul");
let served = { sessions: [], llm_configured: true };
const api = async () => ({ ok: true, json: async () => served });

const ctx = {};
/* The press hold (railhold_check's subject) is state refreshSessions reads
   at the top of its redraw; lifted by line, as that harness does, so this
   one never holds the rail. */
const holdMs = src.match(/^const RAIL_HOLD_MS = .+$/m);
const heldUntil = src.match(/^let railHeldUntil = .+$/m);
const pending = src.match(/^let railRedrawPending = .+$/m);
if (!holdMs || !heldUntil || !pending) throw new Error("cannot locate the rail hold");
new Function(
  "exports", "document", "el", "api", "list", "setTimeout", "meshCache", "sessionGroupByMesh",
  `
let sessionsCache = [], currentName = null, currentPage = "home";
let attachedPid = null, linkState = "down", sessName = null, briefingLLM = true, snapshotName = null;
let sessionsPollPartial = false, sessionsBootPhase = "", daemonBootPhase = null;
let forgetCalls = 0;
function forgetDeadSessions() { forgetCalls += 1; }
function sessionMatchesFilter() { return true; }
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
function railCwdLine(s) { return el("span", "rail-cwd"); }
function railSeenLine(s) { return el("span", "rail-seen"); }
function railMeshTags(name) { return []; }
function handleTag(name) { return null; }
function sessMeshes(name) { return []; }
function openSpawnModal() {}
function openDetail() {}
function $(id) { return list; }
`
  + holdMs[0] + "\n" + heldUntil[0] + "\n" + pending[0] + "\n"
  + slice("railHeld") + "\n"
  + slice("byLineage") + "\n"
  + slice("sessionMeshGroup") + "\n"
  + slice("sessionsRestoringNow") + "\n"
  + slice("profileHarnessLabel") + "\n"
  + slice("restartLabel") + "\n"
  + slice("railEndedText") + "\n"
  + slice("railCreatedText") + "\n"
  + slice("spawnGateSetup") + "\n"
  + slice("restoreEtaText") + "\n"
  + slice("restoreQueueText") + "\n"
  + slice("railMetaText") + "\n"
  + slice("refreshSessions")
  + `
Object.assign(exports, {
  refresh: refreshSessions,
  cache: () => sessionsCache.map((s) => s.name),
  rows: () => sessionsCache,
  forgets: () => forgetCalls,
  restoring: () => sessionsRestoringNow(),
  poll: () => ({ partial: sessionsPollPartial, phase: sessionsBootPhase, socket: daemonBootPhase }),
  setSocketBoot: (phase) => { daemonBootPhase = phase; },
});`
)(ctx, document, el, api, list, setTimeout, [], false);

const RUNNING = (name) => ({ name, status: "busy", harness: "claude", cwd: "" });

(async () => {
  /* --- a ready poll is the old reading: a row it does not list is gone -- */
  served = { sessions: [RUNNING("s1"), RUNNING("s2")], llm_configured: true,
             boot: { phase: "ready", done: 0, total: 0 } };
  await ctx.refresh({ state: "current" });
  check("a ready poll caches its rows", ctx.cache().join(",") === "s1,s2", ctx.cache());
  check("...and the page is not restoring", ctx.restoring() === false, ctx.poll());

  const readyForgets = ctx.forgets();
  served = { sessions: [RUNNING("s2")], llm_configured: true,
             boot: { phase: "ready", done: 0, total: 0 } };
  await ctx.refresh({ state: "current" });
  check("a ready poll drops the row it no longer lists", ctx.cache().join(",") === "s2",
        ctx.cache());
  check("...and forgets the state keyed by it",
        ctx.forgets() === readyForgets + 1, ctx.forgets());

  /* --- a partial poll cannot say that --------------------------------- */
  served = { sessions: [RUNNING("s1"), RUNNING("s2")], llm_configured: true,
             boot: { phase: "restoring", done: 1, total: 2 }, partial: true };
  await ctx.refresh({ state: "current" });
  check("a restoring answer is read as partial",
        ctx.poll().partial === true && ctx.poll().phase === "restoring", ctx.poll());
  check("...and says the page is restoring", ctx.restoring() === true);
  const before = ctx.forgets();
  served = { sessions: [RUNNING("s2")], llm_configured: true,
             boot: { phase: "restoring", done: 2, total: 2 }, partial: true };
  await ctx.refresh({ state: "current" });
  check("a partial answer keeps the running row it does not list",
        ctx.cache().sort().join(",") === "s1,s2", ctx.cache());
  check("...and does not forget the state keyed by it",
        ctx.forgets() === before, ctx.forgets());

  /* The record that lands while the boot is still restoring replaces the
     kept one, so the kept copy is not a second source of truth. */
  served = { sessions: [{ ...RUNNING("s1"), status: "idle" }], llm_configured: true,
             boot: { phase: "restoring", done: 2, total: 2 }, partial: true };
  await ctx.refresh({ state: "current" });
  const landed = ctx.rows().find((s) => s.name === "s1");
  check("a record that lands while restoring replaces the kept row",
        ctx.rows().filter((s) => s.name === "s1").length === 1
          && landed && landed.status === "idle", ctx.rows());

  /* --- the boot ends: the next ready answer is authoritative again ----- */
  const beforeReady = ctx.forgets();
  served = { sessions: [], llm_configured: true,
             boot: { phase: "ready", done: 0, total: 0 } };
  await ctx.refresh({ state: "current" });
  check("a ready answer after the restore drops what it does not list",
        ctx.cache().join(",") === "", ctx.cache());
  check("...and forgets their state, as it always did",
        ctx.forgets() === beforeReady + 1, ctx.forgets());
  check("...and the page is not restoring", ctx.restoring() === false, ctx.poll());

  /* --- an older daemon: no boot fields, the socket still knows -------- */
  /* A poll body without `boot`/`partial` is not "ready" -- it is silent.
     The control socket's own boot reading (claunch-9akgh) is the third
     signal, so a page talking to a daemon whose roster predates the field
     still reads the missing record as "not known yet". */
  ctx.setSocketBoot("restoring");
  check("the socket's boot reading alone says restoring", ctx.restoring() === true);
  ctx.setSocketBoot(null);
  check("...and a ready socket does not", ctx.restoring() === false);

  if (failures) {
    console.log(`${failures} partial-poll check(s) failed`);
    process.exit(1);
  }
  console.log("all partial-poll checks passed");
})();
