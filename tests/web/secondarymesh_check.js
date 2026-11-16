/* The create form's pre-check, and the secondary-mesh row (claunch-lrdva).

   Two things are pinned here, both of them rules rather than rendering:

   - `sessionPrecheck` is the form's step 1. An `error` grade stops the
     create and writes into #create-error; a `warning` needs the operator's
     yes and is shown in full; and a check route that cannot be REACHED must
     let the create through, because the create re-runs the same checks
     server-side and a stale daemon must not take the form offline. That last
     branch is the one a green test is most likely to lose: it is the branch
     that does nothing, so a mutation that deletes it still passes every
     assertion about errors and warnings — unless the test asks.
   - The `meshes` answer is offered on BOTH tabs and travels in both payloads.
     A secondary mesh is not a child-only idea, and a picker that sends
     nothing is a box the operator fills in for no effect.
   - The row is one checkbox per mesh, not a multiple select
     (claunch-lrdva.1): the count is 0..n, a tick is released with one click
     rather than a ctrl+click, and the mesh picked in the row above stands
     here ticked AND disabled instead of being left out of the list.

   The harness runs the shipped app.js, sliced: not a re-typed copy, so a
   change to the function under test is what these checks see. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* ---- the markup ------------------------------------------------------- */

check("the secondary-mesh row exists, under the Mesh row it adds to",
      html.includes('id="new-meshes-list"'), true);
check("...drawn as one checkbox per mesh, so a tick is released with one click",
      /id="new-meshes-list" class="new-check-list"/.test(html), true);
check("...with no multiple select left behind, whose deselect needs a ctrl+click",
      /<select name="meshes"/.test(html), false);
check("...hidden until the mesh poll offers something to add",
      /id="new-meshes-row" class="new-check-row hidden"/.test(html), true);

/* ---- the payload config ---------------------------------------------- */

/* sessionFormConfig is a data function; it is read through the shipped
   source rather than re-typed, so a mode added later is covered by the same
   loop. Both modes must carry 'meshes': the row is on both tabs. */
const modes = ["new", "spawn"];
for (const mode of modes) {
  const block = src.slice(src.indexOf(`    ${mode}: {`),
                          src.indexOf("    },", src.indexOf(`    ${mode}: {`)));
  check(`the ${mode} payload carries 'meshes'`,
        /payload: \[[^\]]*"meshes"/s.test(block), true);
}

/* ---- sessionPrecheck, against stubs ---------------------------------- */

let answer = null;   // what `api` will do
let confirmed = null;
let confirmText = "";
const shown = [];

const ctx = {};
new Function("ctx", "api", "window", "$", `
${slice("sessionPrecheck")}
ctx.sessionPrecheck = sessionPrecheck;
`)(ctx,
   async (url, opts) => answer(url, opts),
   { confirm: (text) => { confirmText = text; return confirmed; } },
   (id) => ({ textContent: "", classList: {
     add: () => {}, remove: () => {},
   }, _id: id }));

const err = {
  _text: "",
  set textContent(v) { this._text = v; shown.push(v); },
  get textContent() { return this._text; },
  classList: { _hidden: true, add() { this._hidden = true; },
               remove() { this._hidden = false; } },
};

async function run(payload = {}, parent = "") {
  answer = async () => ({ ok: true, status: 200, json: async () => ({}) });
  return ctx.sessionPrecheck(payload, err, parent);
}

async function main() {
  /* Nothing to say: straight through, and no confirm was raised — a form
     that asks "create it anyway?" over an empty answer trains the operator
     to dismiss the question. */
  confirmText = "";
  answer = async () => ({ ok: true, status: 200,
                          json: async () => ({ warnings: [], errors: [] }) });
  check("a clean check lets the create through", await ctx.sessionPrecheck({}, err), true);
  check("...without asking the operator anything", confirmText, "");

  /* An error stops it, in the place every other refusal appears. */
  err.textContent = "";
  answer = async () => ({ ok: true, status: 200, json: async () => ({
    warnings: [],
    errors: ["landing receiver could not be checked for 'w1': a mesh could not be read"],
  }) });
  check("an error grade stops the create", await ctx.sessionPrecheck({}, err), false);
  check("...and says why in #create-error",
        err.textContent.includes("could not be checked"), true);
  check("...marked visible", err.classList._hidden, false);

  /* A warning is creatable: the operator sees the whole text and answers. */
  const warning = "no session would take a landing request from session 'w1': ...";
  let seenPayload = "";
  answer = async (url, opts) => {
    seenPayload = JSON.parse(opts.body);
    return { ok: true, status: 200, json: async () => ({ warnings: [warning], errors: [] }) };
  };
  confirmed = false;
  check("a warning the operator declines does not create",
        await ctx.sessionPrecheck({ a: 1 }, err), false);
  check("...and the warning was shown in full", confirmText.includes(warning), true);
  confirmed = true;
  check("a warning the operator accepts lets the create through",
        await ctx.sessionPrecheck({ a: 1 }, err, "p1"), true);
  check("...and the parent travels in the body, because the check route reads it there",
        [seenPayload.a, seenPayload.parent], [1, "p1"]);

  /* The branch that does nothing, and therefore the one a mutation deletes
     silently: a route that cannot be reached is not a refusal. A stale daemon
     answers 404 (the route does not exist yet) and the form has to keep
     working; a network throw is the same case from the other side. */
  confirmed = null;
  confirmText = "";
  answer = async () => ({ ok: false, status: 404, json: async () => ({}) });
  check("a 404 from the check route lets the create through",
        await ctx.sessionPrecheck({}, err), true);
  check("...without a confirm", confirmText, "");
  answer = async () => { throw new Error("daemon unreachable"); };
  check("an unreachable check route lets the create through",
        await ctx.sessionPrecheck({}, err), true);

  /* A real answer that is NOT ok still carries the reason; dropping it would
     turn the daemon's own explanation into a silent pass. */
  answer = async () => ({ ok: false, status: 400,
                          json: async () => ({ errors: ["no mesh named 'x'"] }) });
  check("a 400 with errors stops the create", await ctx.sessionPrecheck({}, err), false);
  check("...and carries the daemon's words", err.textContent.includes("no mesh named"), true);

  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("secondary mesh / precheck: all checks passed");
}

main().catch((e) => { console.error(e); process.exit(1); });
