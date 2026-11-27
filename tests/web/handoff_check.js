/* quick-fork and handoff (daemon/handoff.py) on the page: which header
   button a record gets, what the merge button says while a request is
   pending, what a press posts, and that a second press is the plain kill. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);
const html = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "index.html"),
  "utf8"
);

const a = src.indexOf("/* ---- quick-fork and handoff (daemon/handoff.py)");
const b = src.indexOf("/* ---- end quick-fork and handoff", a);
if (a < 0 || b <= a) throw new Error("cannot locate the quick-fork section");
const code = src.slice(a, b);

function button() {
  const classes = new Set();
  return {
    textContent: "", title: "", handlers: {}, classes, attrs: {},
    classList: {
      toggle(name, on) { on ? classes.add(name) : classes.delete(name); },
    },
    setAttribute(name, value) { this.attrs[name] = String(value); },
    addEventListener(name, fn) { this.handlers[name] = fn; },
  };
}

const buttons = { "term-fork": button(), "term-merge": button() };
const calls = [];
const replies = [];
const errors = [];
const kills = [];
// A press on a paused copy's merge answers through the browser alert
// (app.js requestHandoff) instead of posting a request the daemon refuses.
const alerts = [];
const alert = (message) => { alerts.push(message); };
let refreshes = 0;
const location = { hash: "" };

// The merge press reads GET /merge-check first (claunch-fnu6g.5); it is
// answered here at once with "nothing found", so the press goes straight on
// and `calls` keeps only the routes this check is about.
const mergeChecks = [];
const api = (url, options) => {
  if (url.endsWith("/merge-check")) {
    mergeChecks.push(url);
    return Promise.resolve(response({ checked: true, findings: false, lines: [] }));
  }
  calls.push({ url, options });
  return new Promise((resolve, reject) => replies.push({ resolve, reject }));
};
const modalInfo = async (title, detail) => { errors.push([title, detail]); };
const refreshSessions = async () => { refreshes += 1; };
const killSession = async (name) => { kills.push(name); };
const $ = (id) => buttons[id];

// The fork dialog: what it was asked, and what the next press answers. A
// null answer is Cancel, an object is a pressed action merged with the
// picked option — the shape showModal actually resolves to.
const modals = [];
let modalAnswer = {};
const showModal = async (spec) => { modals.push(spec); return modalAnswer; };
// Neither of these is on the session record; the page reads them from the
// mesh and cflow polls, so the check supplies the same two readers.
let meshOf = {};
let runOf = {};
let roleOf = {};

const ctx = {};
new Function(
  "exports", "$", "api", "modalInfo", "refreshSessions", "killSession", "location",
  "alert", "showModal", "meshOf", "runOf", "roleOf",
  `let currentName = "a";
   ${src.slice(src.indexOf("const HEADER_VERBS = {"), src.indexOf("\n}\n", src.indexOf("function runHeaderVerb(")) + 2)}
   let sessionsCache = [
     {name: "a", status: "busy", harness: "claude", conversation_id: "u1"},
     {name: "a-qf1", status: "idle", harness: "claude", conversation_id: "u2", quick_fork_of: "a"},
     {name: "py", status: "busy", harness: "py"},
     {name: "hq", status: "exited", held_at: "t", harness: "claude", conversation_id: "u3", quick_fork_of: "a"},
     {name: "pq", status: "exited", paused_at: "t", harness: "claude", conversation_id: "u4", quick_fork_of: "a"},
     {name: "kq", status: "exited", harness: "claude", conversation_id: "u5", quick_fork_of: "a"},
     {name: "arq", status: "exited", archived_at: "t", harness: "claude", conversation_id: "u6", quick_fork_of: "a"},
   ];
   function railCardRecord(name) { return sessionsCache.find((s) => s.name === name) || null; }
   function sessMeshes(name) { return meshOf[name] ? [{mesh: meshOf[name], role: roleOf[name] || ""}] : []; }
   function sessCflowRun(name) { return runOf[name] ? {workflow: runOf[name]} : null; }
   function openSessionModal(opts) { return showModal(opts); }
   // Opening the copy goes through the one entry point (contract 2.5).
   ${src.slice(src.indexOf("function openSession("), src.indexOf("function bindSessionLinkClicks("))}
   ${src.slice(src.indexOf("function sessionFormConfig("), src.indexOf("function createSessionFormView("))}
   ${code}
   Object.assign(exports, {
     forkControlState, handoffControlState, quickForkSession, requestHandoff,
     quickForkMergeTarget,
     cancelHandoff, syncSessionHandoffControls, railCardQuickFork,
     quickForkInheritance, openQuickForkModal,
     quickForkExclusiveHolders, quickForkRoleState,
     sessions: () => sessionsCache,
     setCurrent: (name) => { currentName = name; },
   });`
)(ctx, $, api, modalInfo, refreshSessions, killSession, location,
  alert, showModal, meshOf, runOf, roleOf);

let failures = 0;
function check(name, actual, expected) {
  if (JSON.stringify(actual) === JSON.stringify(expected)) return;
  failures += 1;
  console.log(`FAIL ${name}: ${JSON.stringify(actual)} != ${JSON.stringify(expected)}`);
}

const response = (body, ok = true, status = 200) => ({
  ok, status, json: async () => body,
});

(async () => {
  check("the header carries both buttons, hidden until a record earns them",
        [/id="term-fork" class="term-btn hidden"/.test(html),
         /id="term-merge" class="term-btn hidden"/.test(html)],
        [true, true]);

  // The pair reads the SESSION LIST (quick_fork_of, handoff), which arrives
  // on the poll — so the poll has to repaint it. Hung off setStatusBadge
  // alone it was repainted only when the status changed, and a tab attached
  // before the first list landed hid both buttons for good: a copy with no
  // way back, reported live on s556-qf1. Asserted on the source outside this
  // section because that caller is refreshSessions, not sliced here.
  const poll = src.slice(0, a);
  check("the session poll repaints the fork/merge pair, not only setStatusBadge",
        /syncSessionHandoffControls/.test(poll), true);

  // which button a record gets
  check("a live claude session with a conversation gets fork, not merge",
        ctx.forkControlState(ctx.sessions()[0]), { fork: true, merge: false });
  check("a quick-fork gets merge, and fork too: a copy can be copied again",
        ctx.forkControlState(ctx.sessions()[1]), { fork: true, merge: true });

  // where a merge lands: the origin while live, else the nearest live above
  const chain = [
    {name: "r", status: "idle"},
    {name: "o", status: "exited", parent: "r"},
    {name: "o-qf1", status: "exited", parent: "o", quick_fork_of: "o"},
    {name: "o-qf1-qf1", status: "idle", parent: "o-qf1", quick_fork_of: "o-qf1"},
  ];
  check("a live origin takes the merge",
        ctx.quickForkMergeTarget({name: "a-qf1", quick_fork_of: "a", parent: "a"}, ctx.sessions()).target,
        "a");
  check("an ended origin delegates up the copies and then the parents",
        ctx.quickForkMergeTarget(chain[3], chain),
        {origin: "o-qf1", target: "r", chain: [
          {name: "o-qf1", state: "exited"}, {name: "o", state: "exited"}, {name: "r", state: "live"}]});
  check("a removed origin is stepped over to the (escalated) parent",
        ctx.quickForkMergeTarget({name: "x", quick_fork_of: "gone", parent: "r"}, chain),
        {origin: "gone", target: "r", chain: [{name: "gone", state: "gone"}, {name: "r", state: "live"}]});
  check("nothing live above: no target",
        ctx.quickForkMergeTarget({name: "y", quick_fork_of: "o"}, chain.slice(1)).target, "");
  check("a session that is not a copy has no merge target",
        ctx.quickForkMergeTarget({name: "z"}, chain), {origin: "", target: "", chain: []});
  check("a live Codex conversation gets fork",
        ctx.forkControlState({name: "cx", harness: "codex", conversation_id: "u"}),
        {fork: true, merge: false});
  check("a Codex session without a pinned conversation cannot fork",
        ctx.forkControlState({name: "cx", harness: "codex"}),
        {fork: false, merge: false});
  check("a non-claude session gets neither",
        ctx.forkControlState(ctx.sessions()[2]), { fork: false, merge: false });
  // Hold and pause end the program but keep the record and its transcript,
  // so the fork button stays offered there; killed and archived get neither.
  const held = { name: "h", status: "exited", held_at: "t", harness: "claude", conversation_id: "u" };
  const paused = { name: "p", status: "exited", paused_at: "t", harness: "claude", conversation_id: "u" };
  check("a held session can be forked",
        ctx.forkControlState(held), { fork: true, merge: false });
  check("a paused session can be forked",
        ctx.forkControlState(paused), { fork: true, merge: false });
  check("a killed record gets neither",
        ctx.forkControlState({ name: "k", status: "exited", harness: "claude", conversation_id: "u", quick_fork_of: "a" }),
        { fork: false, merge: false });
  check("an archived record gets neither, even while held",
        ctx.forkControlState({ name: "ar", status: "exited", held_at: "t", archived_at: "t",
                               harness: "claude", conversation_id: "u", quick_fork_of: "a" }),
        { fork: false, merge: false });
  check("a held copy keeps both: fork of the copy, merge that wakes it",
        ctx.forkControlState({ ...held, quick_fork_of: "a" }), { fork: true, merge: true });
  check("a paused copy keeps both on screen (merge is withheld by its face)",
        ctx.forkControlState({ ...paused, quick_fork_of: "a" }), { fork: true, merge: true });

  // The merge button's own face decides whether the press is offered: held
  // wakes for the request, paused says resume first.
  const heldFace = ctx.handoffControlState({ ...held, quick_fork_of: "a" });
  check("a held copy's merge says it wakes for the request",
        [heldFace.disabled, /on hold/.test(heldFace.title), /wakes/.test(heldFace.title)],
        [false, true, true]);
  const pausedFace = ctx.handoffControlState({ ...paused, quick_fork_of: "a" });
  check("a paused copy's merge is withheld with a resume reason",
        [pausedFace.disabled, pausedFace.pending, /resume/.test(pausedFace.title)],
        [true, false, true]);
  check("a live copy's merge is offered",
        ctx.handoffControlState(ctx.sessions()[1]).disabled, false);

  ctx.syncSessionHandoffControls();
  check("the attached origin shows fork only",
        [buttons["term-fork"].classes.has("hidden"), buttons["term-merge"].classes.has("hidden")],
        [false, true]);

  // the fork press
  const fork = ctx.quickForkSession("a");
  check("fork posts the quick-fork route with an empty body",
        calls[0], { url: "/api/sessions/a/quick-fork", options: {
          method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" } });
  replies.shift().resolve(response({ session: { name: "a-qf2" }, marker: "qf-1" }));
  await fork;
  check("a fork opens the copy", location.hash, "#/s/a-qf2");
  check("refresh follows a fork", refreshes, 1);

  // the merge press, on the copy
  ctx.setCurrent("a-qf1");
  ctx.syncSessionHandoffControls();
  check("the attached copy shows both fork and merge, merge in its resting face",
        [buttons["term-fork"].classes.has("hidden"), buttons["term-merge"].classes.has("hidden"),
         buttons["term-merge"].textContent, buttons["term-merge"].attrs["aria-disabled"]],
        [false, false, "↩ merge", "false"]);

  // The held copy: merge offered, and the press is a real one.
  ctx.setCurrent("hq");
  ctx.syncSessionHandoffControls();
  check("a held copy shows both buttons and its merge is pressable",
        [buttons["term-fork"].classes.has("hidden"), buttons["term-merge"].classes.has("hidden"),
         buttons["term-merge"].attrs["aria-disabled"],
         /on hold and wakes/.test(buttons["term-merge"].title)],
        [false, false, "false", true]);

  // The paused copy: merge on screen, withheld by aria-disabled (not the
  // disabled attribute, which would swallow the press this check makes).
  ctx.setCurrent("pq");
  ctx.syncSessionHandoffControls();
  check("a paused copy keeps its merge on screen, aria-disabled, with the resume tooltip",
        [buttons["term-merge"].classes.has("hidden"),
         buttons["term-merge"].attrs["aria-disabled"],
         /resume/.test(buttons["term-merge"].title)],
        [false, "true", true]);
  const callsBeforePaused = calls.length;
  const checksBeforePaused = mergeChecks.length;
  const alertBeforePaused = alerts.length;
  const pausedPress = await ctx.requestHandoff("pq", "", "merge");
  check("a forced press on the paused copy's merge answers with the alert and posts nothing",
        [pausedPress, calls.length - callsBeforePaused, mergeChecks.length - checksBeforePaused,
         alerts.length - alertBeforePaused, /paused/.test(alerts.at(-1) || "")],
        [null, 0, 0, 1, true]);

  // Killed and archived copies have no button at all.
  ctx.setCurrent("kq");
  ctx.syncSessionHandoffControls();
  check("a killed copy shows neither button",
        [buttons["term-fork"].classes.has("hidden"), buttons["term-merge"].classes.has("hidden")],
        [true, true]);
  ctx.setCurrent("arq");
  ctx.syncSessionHandoffControls();
  check("an archived copy shows neither button",
        [buttons["term-fork"].classes.has("hidden"), buttons["term-merge"].classes.has("hidden")],
        [true, true]);
  ctx.setCurrent("a-qf1");
  ctx.syncSessionHandoffControls();
  const modalsBeforeMerge = modals.length;
  const merge = ctx.requestHandoff("a-qf1", "", "merge");
  await new Promise((r) => setTimeout(r, 0));
  check("merge posts the handoff route as a request (no text), kind merge",
        calls[1], { url: "/api/sessions/a-qf1/handoff", options: {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind: "merge" }) } });
  replies.shift().resolve(response({ requested: true, kind: "merge", target: "a", requested_at: "t" }));
  await merge;
  check("the pending request is on the record before the next poll",
        ctx.sessions()[1].handoff, { kind: "merge", target: "a", requested_at: "t" });
  check("the merge button wears the pending face",
        [buttons["term-merge"].textContent, buttons["term-merge"].classes.has("kill-winddown")],
        ["merging…", true]);
  check("the pending title names the target and the second press",
        /'a'/.test(buttons["term-merge"].title) && /press again to stop/.test(buttons["term-merge"].title), true);

  // a second press is the plain kill
  await ctx.requestHandoff("a-qf1", "", "merge");
  check("a press while pending is the plain kill, no second request",
        [kills, calls.length], [["a-qf1"], 2]);
  check("both merge presses read the merge check first, nothing found, no popup",
        [mergeChecks, modals.length - modalsBeforeMerge],
        [["/api/sessions/a-qf1/merge-check", "/api/sessions/a-qf1/merge-check"], 0]);

  // withdrawing
  const cancel = ctx.cancelHandoff("a-qf1");
  check("withdraw is the DELETE on the same route",
        calls[2], { url: "/api/sessions/a-qf1/handoff", options: { method: "DELETE" } });
  replies.shift().resolve(response({ cancelled: true }));
  await cancel;
  check("withdraw clears the record and the face",
        [ctx.sessions()[1].handoff, buttons["term-merge"].textContent],
        [undefined, "↩ merge"]);

  // a handoff to a picked session
  const ho = ctx.requestHandoff("a", "py", "handoff");
  check("a handoff names its target",
        JSON.parse(calls[3].options.body), { to: "py", kind: "handoff" });
  replies.shift().resolve(response({ requested: true, kind: "handoff", target: "py" }));
  await ho;
  check("a pending handoff has its own face",
        ctx.handoffControlState(ctx.sessions()[0]).label, "handing off…");

  // refusals
  const refused = ctx.requestHandoff("py", "py", "handoff");
  replies.shift().resolve(response({ error: "cannot hand off to itself" }, false, 400));
  await refused;
  check("an API refusal is reported with the daemon's reason",
        errors[0], ["Could not ask 'py'", "cannot hand off to itself"]);
  const offline = ctx.quickForkSession("a");
  replies.shift().reject(new Error("offline"));
  await offline;
  check("a network failure on fork is reported",
        errors[1], ["Could not quick-fork 'a'", "offline"]);

  // the rail key
  check("q refuses a card with no conversation to copy",
        ctx.railCardQuickFork("py"), false);
  const postsBefore = calls.length;
  const viaKey = ctx.railCardQuickFork("a");
  check("q opens the reusable Fork view without posting",
        [viaKey, modals.at(-1).tab, modals.at(-1).source.name, calls.length],
        [true, "fork", "a", postsBefore]);
  check("q opens Fork on a held session too", ctx.railCardQuickFork("hq"), true);
  check("q opens Fork on a paused session", ctx.railCardQuickFork("pq"), true);
  check("q refuses a killed record", ctx.railCardQuickFork("kq"), false);
  check("q refuses an archived record", ctx.railCardQuickFork("arq"), false);
  check("no mesh exposes no inheritance", ctx.quickForkInheritance({name:"a"}),
        {mesh:"", role:"", parent:""});
  meshOf.a = "mesh-1"; runOf.a = "improv-leader"; roleOf.a = "leader";
  // The origin's own run is NOT what the copy inherits (that is the pair
  // the run declares, read from /children), so it is not carried here.
  check("inheritance reads the same cached mesh and role as the rail, and the parent",
        ctx.quickForkInheritance({name:"a", parent:"g"}), {mesh:"mesh-1", role:"leader", parent:"g"});

  // claunch-9vpeq: the Role row and the leader rule it enforces.
  const roles = [{name:"leader", exclusive:true}, {name:"worker"}, {name:"free-role"}];
  const meshes = [{name:"mesh-1", members:[
    {handle:"a", session:"a", role:"leader", roles:["leader","merger"], local:true},
    {handle:"w", session:"w", role:"worker", local:true}]}];
  const live = [{name:"a", status:"busy"}, {name:"w", status:"idle"}];
  check("a live leader blocks leader in that mesh",
        ctx.quickForkExclusiveHolders("mesh-1", roles, meshes, live), {leader:"a"});
  check("an exited holder does not",
        ctx.quickForkExclusiveHolders("mesh-1", roles, meshes, [{name:"a", status:"exited"}]), {});
  check("a remote holder counts as live",
        ctx.quickForkExclusiveHolders("m2", roles,
          [{name:"m2", members:[{handle:"r", session:"r", role:"leader", local:false}]}], []),
        {leader:"r"});
  check("another mesh is not this one", ctx.quickForkExclusiveHolders("mesh-2", roles, meshes, live), {});
  let st = ctx.quickForkRoleState({roles, holders:{leader:"a"}, originRole:"leader", picked:"", fallback:"free-role"});
  check("a leader's copy starts as worker, leader disabled and named with its holder",
        [st.value, st.error, st.moved, st.options.find((o) => o.value === "leader")],
        ["worker", "", true, {value:"leader", label:"leader — held by a", disabled:true}]);
  st = ctx.quickForkRoleState({roles, holders:{}, originRole:"worker", picked:"", fallback:"free-role"});
  check("a free origin role is the default", [st.value, st.moved], ["worker", false]);
  st = ctx.quickForkRoleState({roles, holders:{}, originRole:"", picked:"free-role", fallback:"free-role"});
  check("a picked role survives", st.value, "free-role");
  st = ctx.quickForkRoleState({roles, holders:{leader:"a"}, originRole:"", picked:"leader", fallback:""});
  check("a held role picked anyway is an error the submit refuses",
        [st.value, /already held by a/.test(st.error)], ["leader", true]);
  await buttons["term-fork"].handlers.click();
  check("header Fork opens the same component", modals.at(-1).tab, "fork");

  // ...and the press sends what was picked.
  const carried = ctx.quickForkSession("a", "",
    { mesh: "mesh-1", workflow: "improv-worker", role: "worker", sibling: true });
  check("a fork that was told to carry them says so in the body",
        JSON.parse(calls[calls.length - 1].options.body),
        { mesh: "mesh-1", workflow: "improv-worker", role: "worker", sibling: true });
  replies.shift().resolve(response({ session: { name: "a-qf4" } }));
  await carried;

  if (failures) process.exit(1);
  console.log("handoff_check: ok");
})();
