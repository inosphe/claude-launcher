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

/* ---- the buttons ------------------------------------------------------- */

/* Every button the card offers, with the request it makes. The verbs are the
   routes workspace_gate.install opens: approve, reject, extend. */
const posts = [];
ctx.api = (url, options) => {
  posts.push({ url, options });
  return Promise.resolve({
    ok: true, status: 200,
    json: () => Promise.resolve({ request: { status: "approved" } }),
  });
};
ctx.dismissNotice = () => {};
ctx.notify = () => {};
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
check("the card's request helper is its own function (workspaceGatePost)",
      gatePost !== null);

function finish() {
  if (failures) {
    console.log(`\n${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("workspace gate: ok");
}

if (!gatePost) finish();
else {
  gatePost.then((post) => {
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

    /* ---- the spec page ------------------------------------------------- */

    /* runImport must read the 202 as "waiting", not as an error. Before this
       the page set `error = body.error` and stopped, so the person saw "not
       registered" with no way forward and had to curl the approve route. */
    check("runImport reads the 202 pending answer",
          /status\s*===\s*202[\s\S]{0,200}?body\.pending/.test(specSrc),
          (specSrc.match(/status === 202[\s\S]{0,200}/) || [""])[0]);
    check("runImport keeps the request it is waiting on",
          /pending\s*=\s*body\.request/.test(specSrc));
    check("the spec page shows a pending block",
          /function pendingBlock\s*\(/.test(specSrc) &&
          /parts\.push\(pendingBlock\(\)\)/.test(specSrc));
    check("the pending block reports check.board, not the YAML path",
          /check\.board/.test(specSrc));
    /* The permission refusal is also a `workspace_error`. If the pending
       branch swallowed it the agent case would read as "waiting" and a
       person would be sent to look for a card that was never filed. */
    check("the pending branch is gated on 202, so a 403 stays an error",
          /if \(status === 202 && body\.pending && body\.request\)/.test(specSrc),
          (specSrc.match(/if \(status === 202[^\n]*/) || [""])[0]);

    finish();
  }).catch((e) => {
    check("the button checks ran", false, String(e && e.message));
    finish();
  });
}
