/* The workspace approval card on the dashboard's notification channel
   (claunch-q72iy, the UI half of claunch-e6iew section 4).

   An import whose spec names a `workspace:` this machine does not know
   answers 202 `{pending: true, request: {...}}` (daemon/spec_api.py). The
   person answers it on a gate card: Approve, Reject, +15 min, each a POST to
   `/api/workspace-requests/{rid}/{verb}`. Before this harness the kind did
   not exist, so `gatePending` (derived from `NOTICE_SOURCES.filter(gate)`)
   had no slot for it and the card could not be drawn at all.

   What this harness holds, and why each one is here:

   * the kind is registered as a gate — a kind with no `gate: true` gets no
     slot in `gatePending`, which is the structural half of the bug;
   * the card says what the SERVER found (`rec.check.board`), not what the
     spec's YAML claimed. `workspace_path` is a string the spec author wrote;
     the whole point of the gate is that the server reads the directory
     itself. A card that echoed the YAML would put the author's claim in
     front of the person deciding whether to trust the directory;
   * every `refresh` the registry names drives the same builder, so an
     unregistered-but-drawn kind is not possible;
   * Approve, Reject and +15 min each POST to their own verb, and the card
     goes away when the request settles.

   The real functions are sliced out of app.js and driven against stubs —
   the same shape as the other tests/web/*_check.js harnesses.

   NOTE the warning this file exists to honour: claunch-gate-card-harness
   -one-callsite-4b6zr found that a harness covering ONE callsite of a gate
   builder stayed green when OTHER kinds lost their Remind wiring. So every
   check below drives the workspace kind specifically, through the function
   that the registry's `refresh` actually names, and the mutation list at the
   bottom of the report names which check each mutation turns red. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const specSrc = fs.readFileSync(path.join(STATIC, "spec-page.js"), "utf8");

let failures = 0;
function check(name, ok, detail) {
  if (!ok) {
    failures++;
    console.log("FAIL " + name +
      (detail === undefined ? "" : ` — ${JSON.stringify(detail)}`));
  }
}

/* ---- the registry entry ------------------------------------------------ */

/* The kind, as NOTICE_SOURCES declares it. Parsed out of the real source so
   that deleting the entry, or dropping `gate: true`, fails here rather than
   in a browser. */
function registryEntry() {
  const start = src.indexOf("const NOTICE_SOURCES = [");
  if (start < 0) throw new Error("missing NOTICE_SOURCES");
  const end = src.indexOf("\n];", start);
  if (end < 0) throw new Error("cannot find the end of NOTICE_SOURCES");
  const block = src.slice(start, end);
  const at = block.indexOf('id: "workspace"');
  if (at < 0) return null;
  // The entry runs from its `{` to the matching `}`, over the lines it spans.
  const open = block.lastIndexOf("{", at);
  let depth = 0;
  for (let j = open; j < block.length; j++) {
    if (block[j] === "{") depth++;
    else if (block[j] === "}") { depth--; if (!depth) return block.slice(open, j + 1); }
  }
  return null;
}

const entry = registryEntry();
check("the workspace kind is registered in NOTICE_SOURCES", entry !== null);
const entryText = entry || "";

/* `gate: true` is what puts a slot in gatePending: that object is built as
   NOTICE_SOURCES.filter((s) => s.gate).map(...), so a kind without it is
   drawn nowhere and counted nowhere, which was the original defect. */
check("the workspace kind is a gate (gate: true)",
      /gate:\s*true/.test(entryText), entryText.slice(0, 200));
check("the workspace kind names its refresh", /refresh:\s*\(\)\s*=>/.test(entryText),
      entryText.slice(0, 200));
check("the workspace kind names its panel row", /row:\s*noticeRowWorkspace/.test(entryText),
      entryText.slice(0, 200));
check("the registry refresh calls refreshWorkspaceGate",
      /refreshWorkspaceGate\s*\(/.test(entryText), entryText.slice(0, 200));

/* gatePending is DERIVED. If a later edit changes that derivation to a
   hand-written list, a registered kind stops getting a slot and this file's
   first checks would still pass — so pin the derivation too. */
check("gatePending is still derived from the gate flag",
      /const gatePending = Object\.fromEntries\([\s\S]{0,200}?NOTICE_SOURCES\.filter\(\(s\) => s\.gate\)/.test(src));
check("the poll list is still derived from the gate flag",
      /NOTICE_SOURCES\.filter\(\(s\) => s\.gate && s\.polled !== false\)/.test(src));

/* ---- the card builder -------------------------------------------------- */

/* The builder, sliced whole. Its collaborators are stubbed: this harness is
   about what the card SAYS and which request its buttons make, not about the
   notification strip's rendering (which the strip's own harnesses cover). */
function slice(name) {
  let start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  // Keep the `async` keyword when the function is async: `indexOf` lands on
  // the word `function`, and a slice from there is a plain function whose
  // `await` does not compile.
  if (src.slice(Math.max(0, start - 6), start) === "async ") start -= 6;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

function el(tag, cls, text) {
  const node = {
    tag, className: cls || "", children: [], parent: null, textContent: "",
    attrs: {}, handlers: {}, disabled: false, title: "",
    appendChild(c) { this.children.push(c); c.parent = this; return c; },
    setAttribute(n, v) { this.attrs[n] = String(v); },
    addEventListener(n, fn) { this.handlers[n] = fn; },
    flat() {
      const out = [];
      const walk = (n) => { out.push(n); n.children.forEach(walk); };
      walk(this);
      return out;
    },
    text() { return this.flat().map((n) => n.textContent || "").join(" "); },
  };
  if (text !== undefined) node.textContent = text;
  return node;
}

/* The card records: one pending request, exactly as workspace_gate.submit
   writes it (id, workspace, candidate, check{ok,board,why}, status). */
function record(over) {
  return Object.assign({
    id: "wr-abc123",
    workspace: "unregistered-ws",
    candidate: "/tmp/shelter-zero/good",
    check: { ok: true, board: true, why: "" },
    status: "pending",
    created_at: "2026-11-12T04:00:00+00:00",
    deadline: "2026-11-12T04:15:00+00:00",
  }, over || {});
}

/* A gate card body is built by workspaceGateBody, which is split from the
   refresh so the refresh's polling (fetch, history, cards) is not needed to
   test what the card says. */
check("the card body is its own function (workspaceGateBody)",
      /function workspaceGateBody\s*\(/.test(src));

/* ---- the refresh that actually puts the card up ------------------------ */

/* The remaining checks drive a REAL refreshWorkspaceGate, not a stub.
   Before this section existed the harness replaced it with `() => {}` and
   then never called it, so `return;` on its first line — a card that never
   appears, which is the original defect — stayed green
   (claunch-gate-card-harness-one-callsite-4b6zr's trap exactly: the function
   that draws was the one thing not measured). */

let drawn = [];       // what noticeCardAdd received
let syncs = [];       // what gateHistorySync received
let opens = [];       // what gateHistoryOpen received
let dismissed = [];   // what dismissNotice received
let answered = null;  // the workspace-requests payload the fake api serves

const noticesMap = new Map();
const host = el("div", "notices");

function refreshCtx() {
  return {
    console, Math, Date, JSON, Set, Map, Array, Object, String, Number,
    el,
    WORKSPACE_GATE_PREFIX: "workspace-gate-",
    WORKSPACE_GATE_WAIT: "expires in 15m unless extended",
    WORKSPACE_GATE_APPROVE_TITLE: "register it and let the import continue",
    WORKSPACE_GATE_REJECT_TITLE: "leave it unregistered; the import fails",
    WORKSPACE_GATE_EXTEND_TITLE: "keep the request waiting",
    notices: noticesMap,
    $: (id) => (id === "notices" ? host : null),
    api: (url) => {
      if (url !== "/api/workspace-requests") throw new Error(`unexpected url ${url}`);
      return Promise.resolve({
        ok: true, status: 200,
        json: () => Promise.resolve(answered || { requests: [] }),
      });
    },
    gateHistorySync: (type, pending, all) => { syncs.push({ type, pending, all }); },
    gateHistoryOpen: (type, rid, title, sub) => { opens.push({ type, rid, title, sub }); },
    gateCardAside: () => false,
    gateSeenAt: () => null,
    noticeCardAdd: (h, node) => { drawn.push(node); if (h && h.appendChild) h.appendChild(node); },
    dismissNotice: (key) => { dismissed.push(key); },
    workspaceGatePost: () => Promise.resolve(true),
    gateAsideActions: (type, rid, key, title) => {
      const box = el("span", "gate-aside");
      box.appendChild(el("button", "", "Hide"));
      box.dataset = { type, rid, key, title };
      return box;
    },
    notify: () => {},
  };
}

/* The three collaborators the refresh reaches for that live outside the
   slice: the body builders (already sliced below), and the aside group. */
const refreshCtxObj = refreshCtx();
vm.createContext(refreshCtxObj);
vm.runInContext([
  (() => { try { return slice("workspaceGateTitle"); } catch { return ""; } })(),
  (() => { try { return slice("workspaceGateSub"); } catch { return ""; } })(),
  (() => { try { return slice("workspaceGateBody"); } catch { return ""; } })(),
  (() => { try { return slice("refreshWorkspaceGate"); } catch { return ""; } })(),
].join("\n"), refreshCtxObj);

check("refreshWorkspaceGate can be compiled out of app.js",
      typeof refreshCtxObj.refreshWorkspaceGate === "function");

/* Counters only. The notices registry is the refresh's own memory of what
   it has drawn — clearing it here would erase the very state the dismissal
   check below reads (the card drawn by the previous answer). */
function reset() { drawn = []; syncs = []; opens = []; dismissed = []; }

async function runRefresh(payload) {
  reset();
  answered = payload;
  await refreshCtxObj.refreshWorkspaceGate();
  return drawn;
}

(async () => {
  /* THE check this section exists for: a pending request becomes a card.
     A `return;` on the refresh's first line leaves `drawn` empty here. */
  const one = [record()];
  const cards = await runRefresh({ requests: one });
  check("the refresh draws a card for a pending request",
        cards.length === 1, `drawn ${cards.length}`);
  const card = cards[0] || el("div");
  const cardText = card.text ? card.text() : "";
  check("the drawn card carries the workspace name", cardText.includes("unregistered-ws"),
        cardText.slice(0, 200));
  check("the drawn card carries the server's board verdict",
        cardText.includes("a beads board is there"), cardText.slice(0, 200));

  /* gateHistorySync is what puts the request in the panel and the bell. A
     card in the strip alone would leave the count at zero. */
  check("the refresh hands the pending list to gateHistorySync",
        syncs.length === 1 && syncs[0].type === "workspace" &&
        Array.isArray(syncs[0].pending) && syncs[0].pending.length === 1,
        JSON.stringify(syncs.map((s) => ({ type: s.type }))));
  check("the refresh opens a history row keyed by the request id",
        opens.length === 1 && opens[0].rid === "wr-abc123", JSON.stringify(opens));

  /* Every request has to reach the aside group — that is where Hide and the
     reminder waits live, and a card without it cannot be dismissed. The
     aside sits inside the card's `.gate-actions` group, so this walks the
     subtree rather than the top level. */
  const flatCard = card.flat ? card.flat() : [];
  check("the refresh gives the card its aside group",
        flatCard.some((c) => c.className === "gate-aside"),
        flatCard.map((c) => c.className).filter(Boolean).join(","));
  check("the aside group is hung under the card's action row",
        flatCard.some((c) => c.className === "gate-actions" &&
                                (c.children || []).some((g) => g.className === "gate-aside")),
        flatCard.map((c) => c.className).filter(Boolean).join(","));

  /* An empty answer reconciles the card away: a settled request must not
     leave a card behind. */
  const gone = await runRefresh({ requests: [] });
  check("an empty answer draws no card", gone.length === 0, `drawn ${gone.length}`);
  check("an empty answer dismisses the card it drew before",
        dismissed.includes("workspace-gate-wr-abc123"), JSON.stringify(dismissed));

  done("refresh");
})();

/* Three async sections run and each reports exactly once: the refresh and
   registry checks above, the panel row's buttons, and the strip's buttons
   with the spec page. One terminal report, printed only when all three have
   finished — otherwise whichever races ahead prints "ok" while the others
   still have failures to add. Keys are used rather than a count so a section
   that reports twice cannot stand in for one that never reported. */
const sectionsSeen = new Set();
function done(which) {
  sectionsSeen.add(which || `anonymous-${sectionsSeen.size}`);
  if (sectionsSeen.size < 3) return;
  if (failures) {
    console.log(`\n${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("workspace gate: ok");
}

const ctx = {
  console, Math, Date, JSON, Set, Map, Array, Object, String, Number,
  el,
  noticePanelButton: (label, cls, title, onClick) => {
    const btn = el("button", cls || "", label);
    btn.title = title || "";
    btn.onclick = onClick;
    return btn;
  },
  gateAsideActions: () => el("div", "aside"),
  gateSessionLink: () => el("a", null, "(session)"),
  noticeStamp: () => "12:00",
  WORKSPACE_GATE_PREFIX: "workspace-gate-",
  WORKSPACE_GATE_WAIT: "expires in 15m unless extended",
};
vm.createContext(ctx);

const sliced = [
  "workspaceGateTitle",
  "workspaceGateSub",
  "workspaceGateBody",
].map((name) => {
  try { return slice(name); }
  catch (e) { return `/* ${name} absent */`; }
}).join("\n");
vm.runInContext(sliced, ctx);

function bodyFor(rec) {
  const box = el("div");
  if (typeof ctx.workspaceGateBody === "function") {
    const got = ctx.workspaceGateBody(rec);
    return got || box;
  }
  // Without the split function there is nothing to test — say so loudly
  // rather than passing silently.
  throw new Error("workspaceGateBody is absent, so the card cannot be read");
}

let rec = record();
let body;
try { body = bodyFor(rec); }
catch (e) { check("the card body can be built from a pending record", false, String(e.message)); body = el("div"); }
const text = body && body.text ? body.text() : "";

/* The name and the candidate path the server resolved. */
check("the card names the workspace", text.includes("unregistered-ws"), text.slice(0, 300));
check("the card shows the candidate directory the server checked",
      text.includes("/tmp/shelter-zero/good"), text.slice(0, 300));
/* THE important one: the board verdict comes from check.board. The wording
   is the daemon's reading, so assert on the pair (board present / absent)
   rather than on one string a hardcoded builder could fake. */
check("the card reports the server's board verdict from check.board",
      text.includes("a beads board is there"), text.slice(0, 300));

/* And the inverse: a record whose check says there is no board must read as
   no board. If the builder hardcoded "board is there" both this and the
   check above would pass, so the pair is what pins it. */
let bare = el("div");
try {
  bare = bodyFor(record({ check: { ok: false, board: false, why: "no beads board" } }));
} catch (e) { /* reported above */ }
const bareText = bare.text ? bare.text() : "";
check("a record with no board does not claim one",
      !bareText.includes("a beads board is there") && bareText.includes("no beads board"),
      bareText.slice(0, 300));

/* A record the server could not check carries no `board` at all; its `why`
   is what the person must read. */
let unchecked = el("div");
try {
  unchecked = bodyFor(record({ check: { ok: false, why: "no such directory" } }));
} catch (e) { /* reported above */ }
const uncheckedText = unchecked.text ? unchecked.text() : "";
check("a record the server could not check says why",
      uncheckedText.includes("no such directory"), uncheckedText.slice(0, 300));

/* The `apply` callback runImport hands to the page's run(). Sliced out of the
   real source so the checks above drive the shipped branch rather than a
   paraphrase of it. `scope` is the object whose `pending`/`error`/`notice`
   the callback assigns — the page's own state, reduced to the three fields
   this file reads. */
const scope = { pending: null, error: "", notice: "" };
function importCallback() {
  const lead = 'run("import", { leader: choice, profile: profile.trim() }, ';
  const at = specSrc.indexOf(lead);
  if (at < 0) return null;
  const cbStart = at + lead.length;
  // Walk the callback in three pieces rather than counting braces from the
  // start: the parameter list's own parens would close the depth counter
  // before the arrow, so `({x}) => {...}` sliced to `({x})` — lost.
  if (specSrc[cbStart] !== "(") return null;
  let j = cbStart, depth = 0;
  for (; j < specSrc.length; j++) {            // 1. the parameter list
    if (specSrc[j] === "(") depth++;
    else if (specSrc[j] === ")") { depth--; if (!depth) { j++; break; } }
  }
  const arrow = specSrc.slice(j);
  if (!arrow.startsWith(" => ")) return null;
  j += 4;                                       // 2. the arrow
  if (specSrc[j] !== "{") return null;
  let d2 = 0;
  for (; j < specSrc.length; j++) {            // 3. the block
    if (specSrc[j] === "{") d2++;
    else if (specSrc[j] === "}") { d2--; if (!d2) { j++; break; } }
  }
  const body = specSrc.slice(cbStart, j);
  /* Each call starts from `scope`'s CURRENT fields and writes them back.
     Declaring them once outside the wrapper would freeze the first call's
     values, so resetting scope.pending between calls would not reset what
     the callback sees — and the 403 checks would inherit the previous
     202's pending. */
  const fn = new Function("scope", "console",
    "return (...a) => {" +
    " let pending = scope.pending, error = scope.error, notice = scope.notice, log = [];" +
    ' const leaderError = "";' +
    " const f = " + body + ";" +
    " f(...a);" +
    " scope.pending = pending; scope.error = error; scope.notice = notice; };");
  void fn;                                  // the body must be built per call
  return (...args) => fn(scope, console)(...args);
}

/* ---- the buttons ------------------------------------------------------- */

/* Every button the card offers, with the request it makes. The verbs are the
   routes workspace_gate.install opens: approve, reject, extend. */
const posts = [];
let postAnswer = () => ({ ok: true, status: 200,
  json: () => Promise.resolve({ request: { status: "approved" } }) });
ctx.api = (url, options) => {
  posts.push({ url, options });
  return Promise.resolve(postAnswer());
};
const notified = [];
ctx.dismissNotice = () => {};
ctx.notify = (...args) => { notified.push(args); };
ctx.refreshWorkspaceGate = () => {};

/* The post helper is what the buttons call. It is `async`, so it is compiled
   inside an async wrapper and handed back rather than run at top level. */
let gatePost = null;
try {
  const text = slice("workspaceGatePost");
  gatePost = vm.runInContext(
    `(async () => {\n${text}\n  return workspaceGatePost;\n})()`, ctx);
} catch (e) {
  check("the card's request helper is its own function (workspaceGatePost)",
        false, String(e.message));
}
/* ---- the panel row's own buttons ------------------------------------- */

/* The strip's card and the panel's row are two surfaces for one request.
   Checking only the strip left the row free to lose its buttons — the
   surface a person reading the notifications panel actually clicks.

   This section gets its OWN context. Stubbing `api` and `noticePanelButton`
   on the shared `ctx` would reach into the card section below, whose
   resolution happens later: it would then post through this section's
   recorder and fail checks it has nothing to do with. */
(() => {
  const rowPosts = [];
  const rowButtons = [];
  const rowCtx = {
    console, Math, Date, JSON, Set, Map, Array, Object, String, Number,
    el,
    WORKSPACE_GATE_APPROVE_TITLE: "register it and let the import continue",
    WORKSPACE_GATE_REJECT_TITLE: "leave it unregistered; the import fails",
    WORKSPACE_GATE_EXTEND_TITLE: "keep the request waiting",
    WORKSPACE_GATE_PREFIX: "workspace-gate-",
    WORKSPACE_GATE_WAIT: "expires in 15m unless extended",
    api: (url, options) => { rowPosts.push({ url, options });
      return Promise.resolve({ ok: true, status: 200,
        json: () => Promise.resolve({ request: { status: "approved" } }) }); },
    notify: () => {},
    refreshWorkspaceGate: () => {},
    /* Mirrors the real noticePanelButton (app.js:67188): it attaches the
       handler with addEventListener, not .onclick. A stub that wired .onclick
       would let a row whose buttons used either style pass, and would break
       the moment the section drove the handler the real one installs. */
    noticePanelButton: (label, cls, title, onClick) => {
      const btn = el("button", cls || "", label);
      btn.title = title || "";
      btn.addEventListener("click", (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();
        onClick(btn);
      });
      rowButtons.push(btn);
      return btn;
    },
    gateAsideActions: () => el("span", "gate-aside"),
  };
  vm.createContext(rowCtx);
  vm.runInContext([
    (() => { try { return slice("workspaceGateTitle"); } catch { return ""; } })(),
    (() => { try { return slice("workspaceGateSub"); } catch { return ""; } })(),
    (() => { try { return slice("workspaceGateBody"); } catch { return ""; } })(),
    (() => { try { return slice("workspaceGatePost"); } catch { return ""; } })(),
    (() => { try { return slice("noticeRowWorkspace"); } catch { return ""; } })(),
  ].join("\n"), rowCtx);
  check("the panel row is its own function (noticeRowWorkspace)",
        typeof rowCtx.noticeRowWorkspace === "function");
  if (typeof rowCtx.noticeRowWorkspace !== "function") { done("panel"); return; }

  rowCtx.noticeRowWorkspace(el("div"), el("div", "head"), el("div", "gate-actions"),
                            record());
  check("the panel row offers all three verbs",
        rowButtons.map((b) => b.textContent).join(",") === "Approve,Reject,+15 min",
        rowButtons.map((b) => b.textContent).join(","));

  /* Each row button must make its own request — a row whose buttons were
     drawn but wired to nothing would pass the label check above. */
  Promise.all(rowButtons.map((b) => b.handlers.click({ stopPropagation() {} }))).then(() => {
    const urls = rowPosts.map((p) => p.url);
    check("the row's Approve POSTs to approve",
          urls.includes("/api/workspace-requests/wr-abc123/approve"), urls.join(" "));
    check("the row's Reject POSTs to reject",
          urls.includes("/api/workspace-requests/wr-abc123/reject"), urls.join(" "));
    check("the row's +15 min POSTs to extend",
          urls.includes("/api/workspace-requests/wr-abc123/extend"), urls.join(" "));
    done("panel");
  }).catch((e) => { check("the panel row's checks ran", false, String(e && e.message)); done("panel"); });
})();

if (!gatePost) done("card");
else {
  gatePost.then(async (post) => {
    for (const verb of ["approve", "reject", "extend"]) {
      posts.length = 0;
      const btn = el("button", "", verb);
      post(rec, verb, btn);
      const call = posts[0];
      check(`the ${verb} button POSTs to its own verb`,
        !!call && call.url === `/api/workspace-requests/${rec.id}/${verb}`,
        call ? call.url : "(no request)");
      check(`the ${verb} button uses POST`,
        !!call && call.options && call.options.method === "POST",
        call && call.options ? call.options.method : "(none)");
    }

    /* ---- approve that did not register -------------------------------
       The click re-checks the directory (workspace_gate.approve). A board
       that went away between the card and the click settles the request as
       a refusal while the HTTP status is still 200 — so the card must say
       "not registered" instead of vanishing as though it had worked. This
       branch had no check, and deleting it left the harness green. */
    notified.length = 0;
    postAnswer = () => ({ ok: true, status: 200,
      json: () => Promise.resolve({ request: { status: "refused",
        reason: "the directory has no beads board" } }) });
    // `post` is the helper this .then received: the buttons' own entry point.
    const helper = post;
    await helper(record(), "approve", el("button", "", "Approve"));
    check("an approve that did not register warns instead of going quiet",
      notified.length === 1 &&
      String(notified[0][0] || "").includes("not registered"),
      JSON.stringify(notified.map((a) => String(a[0]))));
    check("the warning names the reason the server gave",
      notified.length === 1 && String(notified[0][1] || "").includes("beads board"),
      JSON.stringify(notified.map((a) => String(a[1]))));

    /* The happy path stays quiet: a real approval must not warn, or the
       warning would mean nothing. */
    notified.length = 0;
    postAnswer = () => ({ ok: true, status: 200,
      json: () => Promise.resolve({ request: { status: "approved" } }) });
    await helper(record(), "approve", el("button", "", "Approve"));
    check("a successful approve raises no warning", notified.length === 0,
      JSON.stringify(notified.map((a) => String(a[0]))));

    /* ---- the spec page ------------------------------------------------- */

    /* runImport must read the 202 as "waiting", not as an error. Before this
       the page set `error = body.error` and stopped, so the person saw "not
       registered" with no way forward and had to curl the approve route.

       Nothing here matches the source text. A regex over the condition
       (`status === 202 && body.pending`) goes red when a reformat changes the
       spacing while the behaviour is intact — measured: `if (  202 === status
       && body.pending  &&  body.request )` turned the old check red with the
       page behaving identically. The behaviour is what is held below.

       The rendering side (that a pending block exists and reads check.board)
       is still a source check, because the block is drawn by a render pass
       this file does not stand up. It is kept narrow and named as such. */
    check("the spec page has a pending block wired into its render",
          /function pendingBlock\s*\(/.test(specSrc) &&
          /parts\.push\(pendingBlock\(\)\)/.test(specSrc),
          "source-text check: the render pass is not exercised here");
    check("the pending block reports check.board, not the YAML path",
          /check\.board/.test(specSrc),
          "source-text check: the render pass is not exercised here");
    /* The permission refusal is also a `workspace_error`. If the pending
       branch swallowed it the agent case would read as "waiting" and a
       person would be sent to look for a card that was never filed.

       This is driven by BEHAVIOUR, not by matching the source text. The
       earlier version of this check was a regex over spec-page.js's literal
       condition, which goes red when the wording changes while the behaviour
       is intact and stays green when the branch is reordered around it. The
       three real payloads are fed to the real callback below. */
    const apply = importCallback();
    check("runImport's answer callback can be lifted out of spec-page.js",
          typeof apply === "function");

    if (typeof apply === "function") {
      const state = () => ({ pending: scope.pending, error: scope.error,
                             notice: scope.notice });

      /* 202 + pending + request: the import is waiting on a person. */
      scope.pending = null; scope.error = "stale"; scope.notice = "stale";
      apply({ ok: false, status: 202, body: { pending: true,
        request: { id: "wr-1" }, error: "not registered",
        workspace_error: true, log: [] } });
      check("a 202 pending answer is read as waiting, not as an error",
            scope.pending && scope.pending.id === "wr-1" && !scope.error,
            JSON.stringify(state()));

      /* 403, unregistered workspace: carries workspace_error but no pending
         and no request. It must stay an error. */
      scope.pending = null; scope.error = ""; scope.notice = "";
      apply({ ok: false, status: 403, body: { error: "an agent's import of an unknown workspace is refused",
        workspace_error: true, log: [] } });
      check("a 403 unregistered refusal stays an error and files no pending",
            !scope.pending && String(scope.error).includes("unknown workspace"),
            JSON.stringify(state()));

      /* 403, permission: no workspace_error at all. */
      scope.pending = null; scope.error = ""; scope.notice = "";
      apply({ ok: false, status: 403, body: { error: "not allowed", log: [] } });
      check("a plain 403 stays an error and files no pending",
            !scope.pending && String(scope.error).includes("not allowed"),
            JSON.stringify(state()));

      /* A 202 that carries no request is not a waiting answer either — a
         pending with nothing to show would put up an empty approval card. */
      scope.pending = null; scope.error = ""; scope.notice = "";
      apply({ ok: false, status: 202, body: { pending: true, error: "x", log: [] } });
      check("a 202 with no request does not open a waiting card",
            !scope.pending && !!scope.error, JSON.stringify(state()));
    }

    done("card");
  }).catch((e) => {
    check("the button checks ran", false, String(e && e.message));
    done("card");
  });
}
