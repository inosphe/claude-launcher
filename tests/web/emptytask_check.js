/* The empty-opening-task question in front of #new-session's submit,
   checked against the shipped handler and the shipped question.

   A session created with no opening task starts knowing nothing about why it
   exists, and the daemon accepts one without a word: `onboard.arrange`
   appends the task block only `if plan.task`, and the opening is delivered
   exactly once — a restore does not replay it. So a submit whose task box is
   blank is asked about once (claunch-1g84z), and the two answers are
   opposite actions: "Create without an opening task" sends it as it stands,
   "Back to the form" is the form, with nothing sent.

   Four things can break silently here:

   - When the question is asked at all. It belongs to the submit whose task
     box answers nothing — and a box holding only spaces or newlines reaches
     the daemon as no task (`onboard.plan` strips it), so it is asked about
     like an empty one. A typed task is the operator's own answer and is not
     asked about.
   - Which answer goes with which press. "Back", Escape and a backdrop press
     must all be the form; only the explicit create may let the submit go on.
   - That nothing is sent before the answer. The check has to sit in the
     handler before the payload is built, before the button is made busy, and
     before the skip-permissions question — that one is about an answer this
     form gave, and asking it first would put two questions up in one submit.
   - That "Back" is not an error. It writes nothing to #create-error: the
     rows keep what was typed and the operator is back where they were.
*/
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8").replace(/\r\n/g, "\n"); // CRLF on a Windows checkout

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

function sliceFrom(marker) {
  const start = src.indexOf(marker);
  if (start < 0) throw new Error(`cannot slice ${marker} from app.js`);
  const open = src.indexOf("{", start);
  let depth = 0;
  for (let i = open; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") {
      depth--;
      if (depth === 0) return src.slice(start, i + 1) + "\n";
    }
  }
  throw new Error(`unbalanced braces after ${marker}`);
}

/* The one piece under test, cut out of app.js and run against stubs: the
   form's task box, and showModal, which is where the question goes. */
function harness() {
  const state = { task: "", answer: null, beads: "new", issueText: "" };
  const modals = [];
  const form = {
    get task() { return { value: state.task }; },
    get beads() { return { value: state.beads }; },
    get issue_text() { return { value: state.issueText }; },
  };
  const ctx = {};
  new Function(
    "exports", "showModal",
    sliceFrom("async function confirmEmptyOpeningTask(") +
    "\nexports.confirm = confirmEmptyOpeningTask;\n"
  )(
    ctx,
    async (opts) => { modals.push(opts); return state.answer; },
  );
  return { state, form, modals, ctx };
}

(async () => {
  /* ---- when the question is asked ---- */
  {
    const h = harness();
    h.state.answer = true;
    h.state.task = "";
    check("a blank task box is asked about",
          [await h.ctx.confirm(h.form), h.modals.length], [true, 1]);

    h.state.task = "   \n\t  ";
    check("...and so is one holding only whitespace, which the daemon strips",
          [await h.ctx.confirm(h.form), h.modals.length], [true, 2]);

    h.state.task = "implement the parser";
    check("a typed task is never asked about",
          [await h.ctx.confirm(h.form), h.modals.length], [true, 2]);
    h.state.task = "  padded but real  ";
    check("...padded or not",
          [await h.ctx.confirm(h.form), h.modals.length], [true, 2]);

    const blank = { get task() { return undefined; } };
    h.state.task = "";
    check("a form with no task row at all still answers rather than throwing",
          await h.ctx.confirm(blank), true);
  }

  /* ---- the presses ---- */
  {
    const h = harness();
    h.state.answer = true;
    check("the explicit create lets the submit go on",
          [await h.ctx.confirm(h.form), h.modals.length], [true, 1]);
    const asked = h.modals[0];
    check("the question is the page's own modal, with one action per answer",
          [asked.title, asked.actions.map((a) => [a.label, a.value])],
          ["Create this session with no opening task?",
           [["Back to the form", null],
            ["Create without an opening task", true]]]);
    check("...asked over the form it came from, so 'Back' has a place to go",
          [asked.overForm], [true]);
    check("...and it says what the empty row costs, including the one-shot "
          + "delivery a restart does not replay",
          [/Opening task row is blank/.test(asked.body),
           /nothing telling it what it is for/.test(asked.body),
           /not replayed/.test(asked.body),
           /restart/.test(asked.body)],
          [true, true, true, true]);

    h.state.answer = null;
    check("Back keeps the form and sends nothing",
          [await h.ctx.confirm(h.form), h.modals.length], [false, 2]);
    h.state.answer = undefined;
    check("an unanswered modal (Escape, a backdrop press) is the same answer",
          await h.ctx.confirm(h.form), false);
  }

  /* ---- a blank task row with the Issue text filled in (claunch-hqec0.1) ---- */
  /* The Issue text is the other place the operator writes what the session
     is for: under Board "new" the submit sends it as the issue's body, and
     the opening carries a note telling the session to read that issue. The
     question is still asked (the task row is blank), but its body must say
     that instead of claiming nothing tells the session what it is for. */
  {
    const h = harness();
    h.state.answer = true;
    h.state.task = "";
    h.state.beads = "new";
    h.state.issueText = "fix the parser\nand its tests";
    check("a blank task beside a filled Issue text is still asked about",
          [await h.ctx.confirm(h.form), h.modals.length], [true, 1]);
    const asked = h.modals[0];
    check("...with the same title and answers",
          [asked.title, asked.actions.map((a) => [a.label, a.value]), asked.overForm],
          ["Create this session with no opening task?",
           [["Back to the form", null],
            ["Create without an opening task", true]], true]);
    check("...saying the Issue text is saved as the issue's body",
          /Issue text/.test(asked.body) && /issue's body/.test(asked.body), true);
    check("...and that the opening tells the session to read that issue",
          /opening carries a note/.test(asked.body) &&
          /read that issue/.test(asked.body), true);
    check("...and not that nothing tells the session what it is for",
          /nothing telling it what it is for/.test(asked.body), false);
    check("...still warning that the opening is delivered once",
          [/not replayed/.test(asked.body), /restart/.test(asked.body)],
          [true, true]);

    h.state.issueText = "   \n ";
    check("whitespace-only Issue text is the plain blank question",
          [await h.ctx.confirm(h.form), h.modals.length,
           /nothing telling it what it is for/.test(h.modals[1].body)],
          [true, 2, true]);

    h.state.issueText = "fix the parser";
    h.state.beads = "existing";
    check("Issue text under another Board answer is not sent, so the plain "
          + "question stands",
          [await h.ctx.confirm(h.form), h.modals.length,
           /nothing telling it what it is for/.test(h.modals[2].body)],
          [true, 3, true]);

    h.state.beads = "none";
    check("...nor under the no-issue answer",
          [await h.ctx.confirm(h.form), h.modals.length,
           /nothing telling it what it is for/.test(h.modals[3].body)],
          [true, 4, true]);

    h.state.beads = "new";
    h.state.task = "implement the parser";
    check("a typed task is still never asked about, Issue text or not",
          [await h.ctx.confirm(h.form), h.modals.length], [true, 4]);
  }

  /* ---- the handler: nothing is sent before the answer ---- */
  {
    const at = src.indexOf('$("new-session").addEventListener("submit"');
    if (at < 0) throw new Error("cannot locate the submit handler in app.js");
    const handler = src.slice(at);
    const ask = handler.indexOf("confirmEmptyOpeningTask(f)");
    const payload = handler.indexOf(
      "const payload = sessionFormPayload(sessionFormView().mode, body);");
    const busy = handler.indexOf("createBusy = true;");
    const skip = handler.indexOf("confirmStartWithoutSkipPermissions(f, parent)");
    check("the handler asks the question",
          ask > 0, true);
    check("...before the payload is built and the button is made busy",
          [ask < payload, ask < busy, payload > 0, busy > 0],
          [true, true, true, true]);
    check("...and before the skip-permissions question, which is about an "
          + "answer this form gave and must not stand on top of it",
          [ask < skip, skip > 0], [true, true]);
    check("...and a Back returns without building one",
          /if \(!\(await confirmEmptyOpeningTask\(f\)\)\) return;/.test(handler),
          true);
    const body = sliceFrom("async function confirmEmptyOpeningTask(");
    check("a Back is not an error: the question never writes #create-error",
          /create-error/.test(body), false);
    check("the modal is the page's, not the browser's",
          [/showModal\(/.test(body), /window\.confirm/.test(body)], [true, false]);
    check("...and the question stands ahead of both uploads and the create "
          + "check, so a Back never claims an upload",
          [ask < handler.indexOf("uploadOpeningImages"),
           ask < handler.indexOf("uploadOpeningFiles"),
           ask < handler.indexOf("await sessionPrecheck(")],
          [true, true, true]);
  }

  if (failures) {
    console.error(`${failures} failure(s)`);
    process.exit(1);
  }
  console.log("empty-opening-task confirm: ok");
})();
