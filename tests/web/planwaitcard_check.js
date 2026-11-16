/* A run stopped on its plan, on the dashboard's notification channel
   (claunch-rzepk).

   The rail carries the wait as a `plan-wait` answer (daemon/cflow2_web
   `_rail_answers`); this harness holds the parts app.js decides on its own:

   * the card's title names the plan, since the wait has no step label to
     name (a title like "waits on your plan decision: plan" is what the
     generic `${word}: ${label}` form would print; a card has one line to
     say what the reader is being asked for);
   * the card says where the decision is taken, because it offers no press
     -- the plan panel has no run endpoint;
   * clicking it opens the solution's own surface: the session with its plan
     pane up, written for THAT session before the hash moves (the pane is
     read from the session's remembered layout when the route renders);
   * the terminal strip points at the plan pane instead of the run page;
   * every other kind keeps the behaviour it had;
   * the closure gate before settlement is the same kind with `gate:
     "closure"`, and is worded apart from the work-start gate on the strip
     and in the card's title (claunch-kjh99);
   * a gate that carries `closes` gets a countdown line on its card, and one
     that carries none gets no line (claunch-kjh99.1).

   The real functions are sliced out of app.js and driven against stubs. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

/* The word map is data the card reads, so it is sliced too: a kind renamed
   in the map and not in the branch is what this catches. */
const wordsStart = src.indexOf("const RUN_GATE_WORDS = {");
const wordsEnd = src.indexOf("\n};", wordsStart) + 3;
if (wordsStart < 0 || wordsEnd < 3) throw new Error("missing RUN_GATE_WORDS");
const WORDS = src.slice(wordsStart, wordsEnd);

let failures = 0;
function check(name, ok, detail) {
  if (!ok) { failures++; console.log("FAIL " + name + (detail === undefined ? "" : ` — ${JSON.stringify(detail)}`)); }
}

/* ---- the stub world --------------------------------------------------- */
function world(opts) {
  const o = opts || {};
  const layout = [];
  const ctx = {
    Math,
    console,
    location: { hash: "" },
    setSessLayout: (name, patch) => {
      if (o.layoutThrows) throw new Error("storage off");
      layout.push([name, patch]);
    },
    // The plan card opens its pane through the shared "show this pane"
    // write (the same one the QA and wrap-up cards use), with the same
    // storage-off behaviour setSessLayout has.
    showPaneChoice: (name, pane) => {
      if (o.layoutThrows) throw new Error("storage off");
      layout.push([name, { split: true, pane }]);
    },
    sessCflowRun: () => null,
    sessCflowGated: () => false,
    sessionLineOnPage: () => true,
    refreshCflow2Rail: () => {},
    termCflow2Answers: () => [],
    cflow2RailCache: {},
    currentPage: "cli",
    currentName: "s1",
    // The card's countdown line: the real one registers a node with the
    // page's tick; here it records what it was asked to count down to.
    noticeClockLine: (prefix, deadline) => ({ prefix, deadline }),
    openedOnThisClock: (secs) => (secs + (o.skew || 0)) * 1000,
  };
  vm.createContext(ctx);
  vm.runInContext([
    WORDS,
    slice("runGatePresses"),
    slice("runGateKindWord"),
    slice("runGateClockLine"),
    slice("runGateTitle"),
    slice("runGateShortfall"),
    slice("openSession"),
    slice("runGateOpen"),
    slice("runGateOpenPlan"),
    slice("runGateWhere"),
    slice("termCflow2Question"),
    slice("termCflowView"),
    "this.api = {runGatePresses, runGateTitle, runGateShortfall, runGateOpen, runGateOpenPlan," +
      " runGateWhere, termCflowView, termCflow2Question, runGateKindWord, runGateClockLine," +
      " words: RUN_GATE_WORDS};",
  ].join("\n"), ctx);
  return { ctx, layout, api: ctx.api };
}

/* ---- the card ---------------------------------------------------------- */
{
  const { api } = world();
  check("the kind has a word of its own",
        api.words["plan-wait"] === "waits on your plan decision", api.words["plan-wait"]);
  const title = api.runGateTitle({ kind: "plan-wait", label: "plan" });
  check("the title names the plan and not the label", title === api.words["plan-wait"], title);
  check("the card says where the decision is taken",
        /plan panel/.test(api.runGateShortfall({ kind: "plan-wait", presses: [] })),
        api.runGateShortfall({ kind: "plan-wait", presses: [] }));
}

/* ---- where a click goes ------------------------------------------------ */
{
  const { api, layout, ctx } = world();
  api.runGateWhere({ kind: "plan-wait", session: "s1" });
  check("the plan pane is opened for that session, before the hash moves",
        layout.length === 1 && layout[0][0] === "s1"
        && layout[0][1].split === true && layout[0][1].pane === "plan", layout);
  check("and the session itself opens", ctx.location.hash === "#/s/s1", ctx.location.hash);
}
{
  const { api, layout, ctx } = world();
  api.runGateWhere({ kind: "ask", session: "s2", label: "coding-approval" });
  check("every other kind opens the session alone, as before",
        layout.length === 0 && ctx.location.hash === "#/s/s2", { layout, hash: ctx.location.hash });
}
{
  const { api, ctx } = world({ layoutThrows: true });
  api.runGateWhere({ kind: "plan-wait", session: "s3" });
  check("a browser that refuses the layout still opens the session",
        ctx.location.hash === "#/s/s3", ctx.location.hash);
}

/* ---- the terminal strip ------------------------------------------------ */
{
  const { ctx } = world();
  ctx.cflow2RailCache = {
    s1: { run: "r1", status: "running", workflow: "improv-worker-v2",
          scope: "s1@main", cwd: "/repo", gated: true,
          answers: [{ kind: "plan-wait", instance: "i1", label: "plan",
                      prompt: "plan 미결정이 해소되기를 기다린다" }] },
  };
  const view = ctx.api.termCflowView();
  check("the strip offers no press for a plan wait", view && view.answers.length === 0, view);
  check("and points at the plan pane",
        view && /plan pane/.test(view.question), view && view.question);
}

/* ---- the closure gate is not worded as the start gate ------------------ */
{
  const { api, layout, ctx } = world();
  check("the closure gate has a word of its own",
        api.words["closure-wait"] === "waits on your plan closure", api.words["closure-wait"]);
  const title = api.runGateTitle({ kind: "plan-wait", gate: "closure", label: "closure" });
  check("its card title names the closure", title === api.words["closure-wait"], title);
  check("the start gate's title is unchanged",
        api.runGateTitle({ kind: "plan-wait", gate: "start", label: "plan" })
          === api.words["plan-wait"]);
  check("an answer with no gate (an older daemon) reads as before",
        api.runGateKindWord({ kind: "plan-wait" }) === "plan-wait"
        && api.runGateKindWord({ kind: "ask", gate: "closure" }) === "ask");
  api.runGateWhere({ kind: "plan-wait", gate: "closure", session: "s1" });
  check("it still opens the plan pane",
        layout.length === 1 && layout[0][1].pane === "plan"
        && ctx.location.hash === "#/s/s1", layout);
}
{
  const { ctx } = world();
  const rail = (answer) => ({
    s1: { run: "r1", status: "running", workflow: "improv-worker-v2",
          scope: "s1@main", cwd: "/repo", gated: true, answers: [answer] },
  });
  ctx.cflow2RailCache = rail({ kind: "plan-wait", gate: "closure", instance: "i2",
                               label: "closure", prompt: "60초 기다린다" });
  const closure = ctx.api.termCflowView();
  check("the strip names the closure gate",
        closure && closure.what === "improv-worker-v2 · v2 · closure — closure-wait",
        closure && closure.what);
  check("and still points at the plan pane",
        closure && closure.answers.length === 0 && /plan pane/.test(closure.question),
        closure && closure.question);
  ctx.cflow2RailCache = rail({ kind: "plan-wait", gate: "start", instance: "i1",
                               label: "plan", prompt: "p" });
  const start = ctx.api.termCflowView();
  check("the start gate's strip is unchanged",
        start && start.what === "improv-worker-v2 · v2 · plan — plan-wait",
        start && start.what);
}

/* ---- the card's gate timer --------------------------------------------- */
{
  const { api } = world({ skew: 5 });
  const line = api.runGateClockLine({ kind: "plan-wait", gate: "closure", closes: 1000 });
  check("a gate with a deadline gets a countdown line, on this page's clock",
        line && line.prefix === "gate timer " && line.deadline === 1005000, line);
  check("an ask inside a timeout window gets one too",
        !!api.runGateClockLine({ kind: "ask", closes: 2000 }));
  check("a gate with no clock gets no line",
        api.runGateClockLine({ kind: "plan-wait", gate: "start" }) === null
        && api.runGateClockLine({ kind: "choose", closes: undefined }) === null);
}
check("the card draws the line and the feed carries the deadline",
      /const clock = runGateClockLine\(rec\);\s+if \(clock\) node\.appendChild\(clock\);/.test(src)
      && /closes: railOpenedSecs\(a\.closes_at\)/.test(src)
      && /gate: a\.gate \|\| ""/.test(src));

/* ---- the two surfaces agree on the kind -------------------------------- */
check("the daemon's kind is the one app.js knows",
      /"plan-wait"/.test(fs.readFileSync(
        path.join(STATIC, "..", "..", "daemon", "cflow2_web.py"), "utf8")));

check("and the daemon's gate words are the ones app.js reads",
      /PLAN_GATE_CLOSURE = "closure"/.test(fs.readFileSync(
        path.join(STATIC, "..", "..", "daemon", "cflow2_web.py"), "utf8")));

if (failures) { console.log(`${failures} failure(s)`); process.exit(1); }
console.log("planwaitcard_check ok");
