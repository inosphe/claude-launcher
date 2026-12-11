/* cflow v2 brief asks in the run view (docs/cflow-v2.md 2.10), run against
   the real cf2QuestionView from app.js with a stub DOM.

   The question comes from GET /api/cflow2/run asks[].question
   (cflow2/question.to_json). Pinned here: sections render in their order,
   text as heading + markdown, the options table as one card per option
   (short columns as tags, prose ones as labelled markdown), and the
   recommendation as data -- data-value / data-recommended on the cards and
   the 권장 chip drawn from that -- with no code per question type.

   Also pinned: the kind chip an ask card wears (cf2AskKind, claunch-uvo5p.1).
   Every ask without a structured question used to be drawn as "approval",
   including a decision ask whose options are request/hold -- the card said
   APPROVAL over a question that has no yes/no in it. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.className = ""; this.textContent = ""; this.dataset = {}; }
  get childNodes() { return this.children; }
  appendChild(c) { this.children.push(c); return c; }
  append(...cs) { for (const c of cs) this.children.push(c); }
}
const document = {
  createElement: (tag) => new Node(tag),
  createTextNode: (text) => { const n = new Node("#text"); n.textContent = text; return n; },
};
function mdInto(node, text) { node.md = text; return node; }
function sliceConst(name) {
  const start = src.indexOf(`const ${name} =`);
  if (start < 0) throw new Error(`cannot locate const ${name} in app.js`);
  return src.slice(start, src.indexOf("};", start) + 2);
}

/* a one-line `const NAME = "...";` */
function sliceConst2(name) {
  const start = src.indexOf(`const ${name} =`);
  if (start < 0) throw new Error(`cannot locate const ${name} in app.js`);
  return src.slice(start, src.indexOf(";\n", start) + 1);
}

const fns = new Function("document", "mdInto",
  [slice("el"), slice("cf2QuestionView"), sliceConst("CF2_ANSWER_MEANINGS"),
   slice("cf2AnswerLegend"), slice("cf2AskLegendItems"), slice("cf2LimitPresses"), slice("cf2LoopRaiseSteps"),
   sliceConst2("CF2_WORKTREE_INPUT"), slice("cf2OptionInput"),
   slice("cf2AnswerHeld"), slice("cf2AskKind")].join("\n") +
  "\nreturn { cf2QuestionView, cf2AnswerLegend, cf2AskLegendItems, cf2LimitPresses," +
  " cf2AnswerHeld, cf2AskKind, cf2OptionInput };")(document, mdInto);
const { cf2QuestionView, cf2AskKind } = fns;

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

const Q = {
  format: "decision",
  options: ["narrow", "full"],
  recommended: "narrow",
  sections: [
    { field: "problem", label: "문제", kind: "text", value: "범위를 정한다" },
    { field: "options", label: "선택지", kind: "table", value: {
      columns: [{ field: "summary", label: "내용" }, { field: "risk", label: "위험" }],
      rows: [
        { name: "narrow", recommended: true, cells: { summary: "좁게", risk: "작음" } },
        { name: "full", recommended: false, cells: { summary: "넓게", risk: null } },
      ] } },
    { field: "recommendation", label: "권장안", kind: "choice", value: "narrow" },
    { field: "why", label: "권장 이유", kind: "text", value: "되돌릴 수 있다" },
  ],
};

const view = cf2QuestionView(Q);
const text = (n) => n.textContent || n.children.map(text).join("");
check("the wrapper", [view.tag, view.className], ["div", "cf2-question"]);
check("sections keep their order: problem, options, the recommendation card",
      view.children.map((c) => c.className), ["cf2-sec", "cf2-sec", "cf2-rec"]);
check("a text section is its label then markdown",
      [view.children[0].children[0].textContent, view.children[0].children[1].md],
      ["문제", "범위를 정한다"]);
const cards = view.children[1].children[1].children;
check("one card per option, the option's name as data",
      cards.map((c) => [c.className, c.dataset.value, c.dataset.recommended || ""]),
      [["cf2-opt-card", "narrow", "true"], ["cf2-opt-card", "full", ""]]);
check("the 권장 chip comes from the data, beside the name",
      cards.map((c) => c.children[0].children.map((x) => x.className)),
      [["cf2-opt rec", "cf2-rec-chip", "cf2-tag", "cf2-tag"], ["cf2-opt", "cf2-tag"]]);
check("short cells are tags, a missing cell left out",
      cards.map((c) => c.children[0].children.slice(-2).map(text)),
      [["내용좁게", "위험작음"], ["full", "내용넓게"]]);
const long = cf2QuestionView({ sections: [{ label: "선택지", kind: "table", value: {
  columns: [{ field: "risk", label: "위험" }],
  rows: [{ name: "a", cells: { risk: "x".repeat(30) } }] } }] });
const body = long.children[0].children[1].children[0].children[1];
check("a prose column is a labelled markdown block under the name",
      [body.className, body.children[0].textContent, body.children[1].md],
      ["cf2-opt-body", "위험", "x".repeat(30)]);
const rec = view.children[2];
check("the recommendation is a card carrying its value, with the reason that follows",
      [rec.dataset.value, rec.children[0].children.map(text), rec.children[1].textContent,
       rec.children[2].md],
      ["narrow", ["권장안", "narrow"], "권장 이유", "되돌릴 수 있다"]);
check("an empty question draws nothing", cf2QuestionView({}).children.length, 0);

/* ---- what each answer button does (claunch-omph3) ----
   The run page draws a .cf2-legend list under every choice, ask and limit
   card; the page's render code feeds it the rows below. */
const PLAIN = [{ name: "approve", description: "enter the task" },
               { name: "decline", description: "the task finishes declined" }];
const BRIEF = [{ name: "narrow", description: "좁게" }, { name: "full", description: "넓게" },
               { name: "reframe", description: "engine text" }];
check("a plain ask lists approve and decline with their fixed meanings",
      fns.cf2AskLegendItems(PLAIN, false).map(([n, m]) => [n, m.split(":")[0]]),
      [["approve", "enter the task"], ["decline", "do not enter the task"]]);
check("a brief ask lists only the built-in reframe (its options are in the question view)",
      fns.cf2AskLegendItems(BRIEF, true).map(([n]) => n), ["reframe"]);
check("...and says reframe re-asks from the reason",
      /frames the question again/.test(fns.cf2AskLegendItems(BRIEF, true)[0][1]), true);
check("a plain ask with its own options lists their descriptions",
      fns.cf2AskLegendItems([{ name: "go", description: "ship it" }], false), [["go", "ship it"]]);
check("a loop limit names its presses and says what each does",
      fns.cf2LimitPresses(false, 25).map(([n, m]) => [n, /fail/.test(m)]),
      [["Allow 5 more", false], ["Allow 15 more", false], ["Stop the loop", true]]);
check("...and what each adds to the extend body",
      fns.cf2LimitPresses(false, 25).map(([, , b]) => b),
      [{ by: 5 }, { by: 15 }, { stop: true }]);
check("the raises scale with the loop's max: a 5-max loop offers 1 and 3",
      fns.cf2LimitPresses(false, 5).map(([n, , b]) => [n, b]),
      [["Allow 1 more", { by: 1 }], ["Allow 3 more", { by: 3 }], ["Stop the loop", { stop: true }]]);
check("...a 1-max loop offers 1 and 2 (never zero, never the same twice)",
      fns.cf2LimitPresses(false, 1).map(([n, , b]) => [n, b.by]),
      [["Allow 1 more", 1], ["Allow 2 more", 2], ["Stop the loop", undefined]]);
check("...and a payload without a max keeps the 5 / 15 pair",
      fns.cf2LimitPresses(false).map(([, , b]) => b), [{ by: 5 }, { by: 15 }, { stop: true }]);
check("a visit limit names its own presses, without a reset",
      fns.cf2LimitPresses(true, 9).map(([n]) => n), ["Allow one more visit", "Stop here"]);
check("...and both carry visits: true",
      fns.cf2LimitPresses(true, 9).map(([, , b]) => b),
      [{ by: 1, visits: true }, { stop: true, visits: true }]);
check("a visit limit under loop.visit_hold offers its raises, the release and stop (claunch-fb1ej)",
      fns.cf2LimitPresses(true, 200, { extend: [50, 100, 200], release: "emergency_merge",
                                       timeout: 300 }).map(([, , b]) => b),
      [{ by: 50, visits: true }, { by: 100, visits: true }, { by: 200, visits: true },
       { release: true, visits: true }, { stop: true, visits: true }]);
check("...and the release names the input it turns off",
      /emergency_merge/.test(fns.cf2LimitPresses(true, 200, { extend: [], release: "emergency_merge" })[0][0]),
      true);
check("a loop limit under loop.limit_hold offers its raises in place of the sized ones (claunch-1ltj1)",
      fns.cf2LimitPresses(false, 500, { extend: [100, 500, 1000] }).map(([n, , b]) => [n, b]),
      [["Allow 100 more", { by: 100 }], ["Allow 500 more", { by: 500 }],
       ["Allow 1000 more", { by: 1000 }], ["Stop the loop", { stop: true }]]);
check("...a release-only hold keeps the sized raises and adds the release",
      fns.cf2LimitPresses(false, 25, { extend: [], release: "on", timeout: 60 }).map(([, , b]) => b),
      [{ by: 5 }, { by: 15 }, { release: true }, { stop: true }]);
check("...and the release names the input it turns off",
      /\bon\b/.test(fns.cf2LimitPresses(false, 25, { release: "on" })[2][0]), true);
const legend = fns.cf2AnswerLegend([["a", "does A"], ["b", ""], ["c", "does C"]]);
check("the legend is a .cf2-legend list, one row per meaning, empty ones left out",
      [legend.tag, legend.className, legend.children.map((li) => li.children.map(text).join(""))],
      ["ul", "cf2-legend", ["a — does A", "c — does C"]]);
check("no meanings, no legend", fns.cf2AnswerLegend([["a", ""]]), null);

/* reframe with an empty reason is held on the page; the others are not */
check("reframe with no reason is held", !!fns.cf2AnswerHeld("reframe", true, "  "), true);
check("reframe with a reason goes", fns.cf2AnswerHeld("reframe", true, "misses X"), "");
check("another option needs no reason", fns.cf2AnswerHeld("narrow", true, ""), "");
check("a plain ask is never held", fns.cf2AnswerHeld("decline", false, ""), "");
check("workspace relocation needs a repository path",
      !!fns.cf2AnswerHeld("new-worktree", false, " ", "round/workspace/workspace-gate"), true);
check("workspace relocation accepts the repository path",
      fns.cf2AnswerHeld("new-worktree", false, "/repo/other", "workspace-gate"), "");
check("another gate keeps its own answer behavior",
      fns.cf2AnswerHeld("new-worktree", false, "", "other-gate"), "");

/* an option's own `input` declaration (claunch-9wghc) decides, on any gate */
const typed = { name: "move", input: "required", input_label: "repository path" };
check("a required option with no text is held, naming its label",
      /repository path/.test(fns.cf2AnswerHeld("move", false, "  ", "any-gate", typed)), true);
check("a required option with text goes",
      fns.cf2AnswerHeld("move", false, "~/repo", "any-gate", typed), "");
check("an optional option goes without text",
      fns.cf2AnswerHeld("note", false, "", "any-gate", { name: "note", input: "optional" }), "");
check("cf2OptionInput reads the declaration",
      fns.cf2OptionInput(typed, "x"), { need: "required", label: "repository path" });
check("cf2OptionInput: no declaration, no input",
      fns.cf2OptionInput({ name: "here" }, "x"), { need: "", label: "" });
check("cf2OptionInput keeps the pre-declaration workspace-gate rule for an older chart",
      fns.cf2OptionInput({ name: "new-worktree" }, "round/workspace-gate").need, "required");
/* claunch-wulwa: the page follows the chart's declaration, as the run does
   (runtime._option_input_check refuses only `required` without text). An old
   chart that declared new-worktree required still holds an empty answer; a
   chart that declares it optional (empty = the current repository) sends it. */
const oldChart = { name: "new-worktree", input: "required",
                   input_label: "새 워크트리를 만들 저장소 경로 (절대 경로 또는 ~/...)" };
const newChart = { name: "new-worktree", input: "optional",
                   input_label: "새 워크트리를 만들 저장소 경로 (절대 경로 또는 ~/..., 비우면 현재 저장소)" };
check("an old required chart holds an empty new-worktree answer",
      !!fns.cf2AnswerHeld("new-worktree", false, "  ", "round/workspace-gate", oldChart), true);
check("a new optional chart sends an empty new-worktree answer",
      fns.cf2AnswerHeld("new-worktree", false, "", "round/workspace-gate", newChart), "");
check("a new optional chart still sends a typed path",
      fns.cf2AnswerHeld("new-worktree", false, "~/works/x", "round/workspace-gate", newChart), "");
check("cf2OptionInput reads the optional declaration on workspace-gate",
      fns.cf2OptionInput(newChart, "round/workspace-gate"),
      { need: "optional", label: newChart.input_label });

/* the run page's cards call these helpers, not a copy of them */
const askCard = src.slice(src.indexOf("for (const a of run.asks || [])"),
                          src.indexOf("const limitCard = "));
check("the ask card holds its press on cf2AnswerHeld before confirm and post",
      /const held = cf2AnswerHeld\([^)]*\);\s*if \(held\) \{[^}]*return;/.test(askCard)
        && askCard.indexOf("cf2AnswerHeld") < askCard.indexOf('post("/api/cflow2/approve"'),
      true);
check("the ask card draws its legend from cf2AskLegendItems",
      askCard.includes("cf2AnswerLegend(cf2AskLegendItems(opts, !!q))"), true);

/* ---- the kind chip (claunch-uvo5p.1) ----
   The chip names what answering the ask does: a brief ask draws its
   question, a decision carries its own options (request/hold), an approval
   only enter/decline. */
check("a brief ask is drawn as its question",
      cf2AskKind({ question: { sections: [] }, kind: "decision" }), "question");
check("a decision ask is not drawn as an approval",
      cf2AskKind({ kind: "decision", prompt: "…",
                   options: [{ name: "request" }, { name: "hold" }] }), "decision");
check("a plain approval keeps its chip", cf2AskKind({ kind: "approval" }), "approval");
check("an ask with no kind is an approval", cf2AskKind({ prompt: "…" }), "approval");
check("no ask at all is an approval", cf2AskKind(null), "approval");
check("the run page's ask card takes its kind from cf2AskKind",
      askCard.includes("cf2Card(cf2AskKind(a)"), true);
const limitSrc = src.slice(src.indexOf("const limitCard = "),
                           src.indexOf("for (const lim of run.loop_limits"));
check("the limit card labels its presses and legend from cf2LimitPresses",
      limitSrc.includes("cf2LimitPresses(visitsKind, lim.max, hold)")
        && limitSrc.includes("cf2AnswerLegend(presses)"),
      true);
const choiceSrc = src.slice(src.indexOf("for (const c of run.choices || [])"),
                            src.indexOf("for (const a of run.asks || [])"));
check("the choice card draws a legend from its options",
      choiceSrc.includes("cf2AnswerLegend((c.options || []).map((o) => [o.name, o.description]))"),
      true);

/* Why the ask is open and who was asked first (cf2AskWhy, claunch-0rjnn):
   drawn from the ask's ``because`` and ``route``, nothing when it has
   neither. A long route reason is cut with the whole text in the tooltip. */
const whyFn = new Function("document", "mdInto",
  [slice("el"), src.slice(src.indexOf("const CF2_ROUTE_REASON_MAX"),
                          src.indexOf(";", src.indexOf("const CF2_ROUTE_REASON_MAX")) + 1),
   slice("cf2AskWhy")].join("\n") + "\nreturn cf2AskWhy;")(document, mdInto);
check("an ask with neither draws nothing", whyFn({ prompt: "…" }).length, 0);
const longWhy = "x".repeat(300);
const why = whyFn({
  because: { choice: "landing", option: "escalate", by: "agent", reason: "delta 0" },
  route: [
    { group: 0, candidates: "worker (ancestor)", who: "worker (ancestor)", reason: longWhy },
    { group: 2, candidates: "leader (sibling)", who: "s15", reason: "every responder abstained" },
  ],
});
check("because and route are two boxes", why.map((n) => n.className),
      ["cf2-ask-why", "cf2-ask-route"]);
check("the because head names the choice, chooser and option", why[0].children[0].textContent,
      "Why this is open: at landing, agent chose 'escalate'");
check("the chooser's reason is drawn as markdown", why[0].children[1].md, "delta 0");
const items = why[1].children[1].children;
check("a long reason is cut and kept whole in the tooltip",
      [items[0].textContent.length < longWhy.length, items[0].title], [true, longWhy]);
check("a step names its group and who was in it", items[1].textContent,
      "leader (sibling) [s15]: every responder abstained");
check("the ask card draws cf2AskWhy", askCard.includes("cf2AskWhy(a)"), true);

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("cflow2question: ok");
