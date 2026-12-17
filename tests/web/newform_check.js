/* The create form's reading order, checked against the shipped markup.

   The form asks for two unrelated things and used to interleave them: what a
   session IS (whose child, which mesh, what role, which run) and what it
   RUNS ON (qualified profile selector, login, directory, args). The second set is
   right by default nearly every time, so it now folds shut under the first —
   and the opening task, whose right answer depends on every row above it,
   sits near the bottom, with only the board question below it: two of that
   question's three answers are read off the task, so it cannot be asked
   first.

   Three things about that arrangement can break silently, so they are pinned
   here:

   - The order itself. A reorder done by moving blocks of HTML is exactly the
     edit that drops a row on the floor, so the named controls are checked as
     a list, not a set.
   - What the fold contains. The rows a child inherits (SPAWN_INHERITS,
     sliced from app.js) are split in two: the ones on the face of the form
     (RUNTIME_PROMOTED — the qualified profile selector and the directory)
     and the ones still folded away. The fold must hold EXACTLY the remainder. Too much
     and its summary speaks for a row that does not in fact travel; too
     little and a row went missing in the move. A row that appears in both
     halves was copied rather than promoted, and the two copies drift.
   - That every field the submit handler reads is still on the form. `f.args`
     on a form with no args row is `undefined`, and the failure surfaces as a
     TypeError at Create time — after the user has filled the form in.

   Plus the two rules that make a shut fold safe, run against stubs:

   - renderRuntimeSummary, because the fold hides the directory and a session
     created in the wrong checkout does not report the mistake — the summary
     line is the only part that stays visible. On a child it may only speak
     for the rows the spawn policy left OPEN: a greyed row still holds
     whatever the form was last showing, which is not what gets created. It
     must also stay OFF the promoted rows: those carry their own labelled
     controls now, and a second rendering of the same value is a
     contradiction waiting to happen.
   - renderProfileHint, because promoting the Profile row answers "which
     profile" and leaves "on whose token" in the fold. --borrow, --null and a
     harness this machine has not installed each make the promoted row's
     answer incomplete in a way that boots and then fails.
   - syncRuntimeFold, because a row the policy hands back is a decision the
     operator cannot see is theirs while it is folded away. It opens the fold
     for that and never shuts it — and, since syncSpawnMode runs on the
     two-second poll, it must not re-open one the operator closed. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const css = fs.readFileSync(path.join(STATIC, "style.css"), "utf8");

let failures = 0;
function cls() {
  const set = new Set();
  return {
    has: (c) => set.has(c),
    add: (c) => set.add(c),
    remove: (c) => set.delete(c),
    contains: (c) => set.has(c),
    toggle: (c, on) => (on ? set.add(c) : set.delete(c)),
  };
}
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

/* ---- the markup ---- */
function block(open, close, from = 0) {
  const start = html.indexOf(open, from);
  if (start < 0) throw new Error(`cannot locate ${open} in index.html`);
  const end = html.indexOf(close, start);
  if (end < 0) throw new Error(`unclosed ${open} in index.html`);
  return { start, end, text: html.slice(start, end) };
}

const form = block('<form id="new-session">', "</form>");
const fold = block('<details id="new-runtime">', "</details>", form.start);

function named(text) {
  return [...text.matchAll(/\bname="(\w+)"/g)].map((m) => m[1]);
}
function ids(text) {
  return [...text.matchAll(/\bid="([\w-]+)"/g)].map((m) => m[1]);
}

const runsOn = block('<fieldset id="new-runs-on">', "</fieldset>", form.start);
const identity = block('<fieldset id="new-identity">', "</fieldset>", form.start);
const where = block('<fieldset id="new-where">', "</fieldset>", form.start);

/* The numbered-card treatment the spawn modal introduced (fdf353f8, "fence
   the spawn form into five decision groups") extended to this form: the
   rows that used to sit above every fieldset (who this session is) now get
   one of their own, and every existing fieldset (plus the runtime fold's
   summary, which has no <legend>) carries the same step badge so the whole
   form reads as one numbered sequence, not six fenced blocks and four
   orphan rows. */
check("Identity fences exactly who the session is",
      named(identity.text), ["parent", "fork_parent", "name", "note"]);
/* The directory opens the form. It decides which checkout every later row
   acts on, and it is the one answer nothing downstream catches: a session
   created in the wrong tree does not refuse, it works. It spent releases
   inside the "How it runs" fold with its value echoed on the fold's summary
   line, which is a place to notice a directory rather than a place to
   choose one. */
/* The project joined the fence above the directory because it answers it:
   picking a project fills the Directory row with that project's default
   workspace (a default — the row stays free), so the two are one question
   asked in two rows, project first. */
check("the fence asks the project, then the directory it answers",
      named(where.text), ["project", "cwd"]);
check("Where it works opens the form, ahead of every other fence",
      [where.start < identity.start, identity.start < runsOn.start],
      [true, true]);
check("...and it is not in the fold any more",
      named(fold.text).includes("cwd"), false);
check("the decision blocks are numbered in reading order",
      [...form.text.matchAll(/class="sess-spawn-step">(\d+)</g)].map((m) => m[1]),
      ["1", "2", "3", "4", "5", "6", "7", "8", "9"]);

/* The reading order: where it works, who it is, whose credentials it holds,
   what it joins, how it runs (folded), what it is told first. */
check("the form's controls read in the new order", named(form.text), [
  "quick_fork_place", "quick_fork_mesh", "quick_fork_role", "quick_fork_workflow",
  // the origin's side items a copy may carry (claunch-yydhs), before the
  // opening task: they decide what the copy starts with, not what it is told
  "quick_fork_copy_plan", "quick_fork_copy_qa", "quick_fork_copy_threads",
  "quick_fork_task", "quick_fork_self_merge",
  // where it works: the project, then the directory its default fills
  "project", "cwd",
  // who it is, and the operator's own note on it (claunch-zy9yk)
  "parent", "fork_parent", "name", "note",
  // whose credentials it holds — promoted out of the fold. The automatic key
  // switch (claunch-d2t79) is asked here too, under the usage readout of the
  // same pool: it is an answer about what happens to THIS session when the
  // credential it was given runs out, so it belongs beside the row that
  // decides whose credential that is.
  "profile", "harness", "model", "effort", "auto_key_switch",
  // what it joins, and what it drives. The secondary-mesh row carries no
  // static `name=` any more (claunch-lrdva.1): its boxes are built one per
  // mesh by syncOnboardPickers, so it is pinned by id just below rather than
  // in this list of named controls.
  "mesh", "role", "workflow", "context",
  // how it runs — folded. The score goal is a session setting the daemon
  // default already answers, not a property of the task text, so it sits
  // here rather than beside the task box it used to be fenced with.
  "borrow", "null_token", "resume", "fork", "score_goal", "window_keepwarm", "skip_permissions",
  "auto_compact", "auto_compact_window", "auto_compact_range", "enable_tool_search", "mcp_surface",
  "codex_yolo", "codex_sandbox", "args",
  // worktree selection is a create-only checkout choice, after the runtime
  // fold so it is not mistaken for an inherited spawn row. The narrowing box
  // sits between the mode's radio and the list it narrows, the way the
  // board's own box sits between its radio and its picker. A spawned
  // child's "parent's checkout" radio leads the row (claunch-r6m9v).
  "worktree_mode", "worktree_mode", "worktree_mode", "worktree_name", "worktree_from_filter", "worktree_from", "worktree_mode",
  "worktree_filter", "worktree_existing", "worktree_session", "worktree_rebase",
  // what it is told first
  "task",
  // where that job is written down — four radios sharing one name, then
  // the rows each of which only one of them opens
  "beads", "beads", "beads", "beads", "issue_text", "issue_filter", "issue",
  // the conversation it arrives in (claunch-m21yg): the topic, the first
  // message, then the sessions seated as guests
  "thread_title", "thread_text", "thread_guests",
]);

check("the arrangement is asked before the machinery",
      named(form.text).indexOf("mesh") < named(form.text).indexOf("borrow"),
      true);
/* The secondary-mesh row (claunch-lrdva.1) carries no static `name=` — its
   boxes are drawn one per mesh by syncOnboardPickers — so its place in the
   reading order is pinned by id: right after the Mesh row it adds to, and
   before the Role row (there is no Handle row: claunch-exo1o). A row that drifted below the fold would
   still be reachable in the DOM and would silently leave the "what it
   joins" group it belongs to. */
{
  const iMesh = form.text.indexOf('name="mesh"');
  const iExtras = form.text.indexOf('id="new-meshes-row"');
  const iRole = form.text.indexOf('name="role"');
  check("the secondary-mesh row sits between the Mesh row and Role",
        [iMesh >= 0, iExtras > iMesh, iRole > iExtras], [true, true, true]);
  check("the form offers no Handle row (claunch-exo1o)",
        [form.text.includes('id="new-handle-row"'), form.text.includes('name="handle"')],
        [false, false]);
}
/* The whole point of the promotion: it is readable without opening anything.
   A Profile or Harness row that drifted back below the fold is the bug this
   pins. */
check("the profile is asked above the fold, not inside it",
      [form.text.indexOf("new-runs-on") < form.text.indexOf("new-runtime"),
       named(fold.text).includes("profile")],
      [true, false]);
check("Profile, Harness, Model and effort are separate runtime choices",
      named(runsOn.text), ["profile", "harness", "model", "effort", "auto_key_switch"]);
check("the credential hint travels with the profile it qualifies",
      ids(runsOn.text).includes("profile-hint"), true);
/* The recommendation those four rows make by themselves (a Claude-harness
   session on a non-Claude provider pays Claude for its permission
   classifier) sits directly under them, on the face of the form: the switch
   it recommends is a row inside the fold, so a line inside the fold too
   would be invisible at the moment it matters. */
check("the provider recommendation sits under the rows that decide it",
      [ids(runsOn.text).includes("new-provider-hint"),
       runsOn.text.indexOf("new-provider-hint") >
         runsOn.text.indexOf('name="effort"'),
       runsOn.text.indexOf("new-provider-hint") <
         runsOn.text.indexOf('id="new-usage"')],
      [true, true, true]);
const BOARD_ROWS = ["beads", "issue_text", "issue_filter", "issue"];
/* The two fences after the opening task: the board answer (two of its three
   shapes are read off the task) and the first thread (claunch-m21yg, which
   names the conversation the task is answered in). */
const AFTER_TASK = [...BOARD_ROWS, "thread_title", "thread_text", "thread_guests"];
check("the opening task is the last thing asked before the board and the thread",
      named(form.text).filter((n) => !AFTER_TASK.includes(n)).slice(-1),
      ["task"]);
check("...and it is not inside the fold",
      named(fold.text).includes("task"), false);
/* The opening task fence asks one thing. The score goal was fenced with it
   and read as a property of the text typed there, while it is a session
   setting with a daemon default of its own — and one that outlives the
   opening, since the goal repeats in reminders. */
check("the task fence asks the task and nothing else",
      named(block('<fieldset id="new-task">', "</fieldset>", form.start).text),
      ["task"]);
check("the score goal moved into the fold with the other session settings",
      named(fold.text).includes("score_goal"), true);
check("the fold sits between the two",
      [form.text.indexOf("new-onboard") < form.text.indexOf("new-runtime"),
       form.text.indexOf("new-runtime") < form.text.indexOf("new-task")],
      [true, true]);
check("the board question comes after the task it is read off",
      form.text.indexOf("new-task") < form.text.indexOf("new-beads"), true);
check("...and is not inside the fold either",
      named(fold.text).includes("beads"), false);

/* The four answers, and the one that opens the picker. A radio group that
   lost its default would submit nothing at all — and the absent answer is
   the one that mints an issue, so the form would silently stop doing what it
   did before this row existed.

   Two of the four are "no issue". They leave the board in the same state, so
   nothing downstream can tell them apart: the difference is what the session
   is TOLD, and one row covering both left it inferring which was meant. The
   labels are pinned for that reason — two rows both reading "No issue" are
   two rows a reader cannot choose between. */
const beadsBox = block('<fieldset id="new-beads">', "</fieldset>", form.start);
check("the board question offers exactly four answers",
      [...beadsBox.text.matchAll(/name="beads" value="([\w-]+)"/g)].map((m) => m[1]),
      ["new", "existing", "none", "none-auto"]);
check("...and the two no-issue rows say which is which",
      [/No issue — wait for my instructions/.test(beadsBox.text),
       /No issue — it picks its own off the board/.test(beadsBox.text)],
      [true, true]);
check("the answer that mints is the one that is checked",
      /value="new" checked/.test(beadsBox.text), true);
check("the issue picker is hidden until it is the answer",
      /id="new-issue-row" class="hidden"/.test(beadsBox.text), true);
/* The other conditional row, and the opposite default: "new" is the answer
   the form arrives on, so the box its text goes in has to be on screen at
   that moment. Shipped with class="hidden" it would be a field nobody could
   find without first picking another answer and coming back. */
check("the issue text is a textarea, not a one-line input",
      /<textarea name="issue_text"/.test(beadsBox.text), true);
check("...and it is visible on arrival, under the answer it belongs to",
      /id="new-issue-text-row"(?![^>]*class="hidden")/.test(beadsBox.text),
      true);

/* Every fence on this form is styled by id, one rule per fieldset, plus one
   shared rule that aligns the step badge in each legend. A fieldset added
   without both lands on the page unfenced — no border, and a badge sitting
   on the baseline instead of beside the label — while every check above it
   passes, because the markup is right and only the styling is missing. That
   is exactly how #new-where shipped in its first draft. */
/* The numbered decision fences only. The harness panels inside the fold are
   fieldsets too, but they are styled by class (.harness-runtime) and carry
   no step badge, so a badge rule is not theirs to be in. */
const FENCES = [...form.text.matchAll(
  /<fieldset id="(new-[\w-]+)"[^>]*>\s*(?:<!--[\s\S]*?-->\s*)?<legend><span class="sess-spawn-step"/g
)].map((m) => m[1]);
check("every fence on the form has a card rule of its own",
      FENCES.filter((id) => !css.includes(`#${id} {`)), []);
const badgeRule = css.slice(css.indexOf("#new-where legend, #new-identity legend"),
                            css.indexOf("#new-runtime > summary {"));
check("...and its legend is in the step-badge rule",
      FENCES.filter((id) => !badgeRule.includes(`#${id} legend`)), []);

/* The hints travel with the field they explain — a directory warning left
   behind in the fold would be pointing at a row that is no longer there. */
check("cwd's hint travels with the promoted directory row",
      [ids(where.text).includes("cwd-hint"), ids(fold.text).includes("cwd-hint")],
      [true, false]);
check("the role stance and the parent hint are not",
      ["role-stance", "parent-hint"].map((i) => ids(fold.text).includes(i)),
      [false, false]);
check("the fold carries the summary line the JS writes into",
      ids(fold.text).includes("new-runtime-sum"), true);

/* Harness runtime layout is explicit. A pair of generic permission rows
   would give Claude and any custom harness Codex terminology merely because
   they expose similar argv capabilities. */
const codexRuntime = block(
  '<fieldset id="new-codex-runtime"', "</fieldset>", fold.start
);
const claudeRuntime = block(
  '<fieldset id="new-claude-runtime"', "</fieldset>", fold.start
);
check("Claude keeps a separate runtime fieldset",
      named(claudeRuntime.text),
      ["skip_permissions", "auto_compact", "auto_compact_window", "auto_compact_range",
       "enable_tool_search", "mcp_surface"]);
check("Claude starts compacting automatically, at the profile's threshold",
      [/name="auto_compact" checked/.test(claudeRuntime.text),
       /name="auto_compact_window"[^>]*value=/.test(claudeRuntime.text)],
      [true, false]);
check("Codex runtime controls have their own fieldset",
      named(codexRuntime.text), ["codex_yolo", "codex_sandbox"]);
check("the two harness layouts share no controls",
      named(claudeRuntime.text).filter((name) =>
        named(codexRuntime.text).includes(name)), []);
check("the Codex fieldset is hidden until Codex is selected",
      /class="harness-runtime hidden"/.test(codexRuntime.text), true);
check("Codex starts in the direct-run mode",
      [/name="codex_yolo" checked/.test(codexRuntime.text),
       /name="codex_sandbox" checked/.test(codexRuntime.text)],
      [true, false]);

/* Pi's panel is a frame: its rows are generated from the harness declaration
   (one checkbox per tool, so the list cannot drift from what the daemon
   says), which is why the markup names no control inside it — and why the
   fold partition below is unaffected by it. */
const piRuntime = block('<fieldset id="new-pi-runtime"', "</fieldset>", fold.start);
check("Pi has a tools fieldset of its own, inside the fold",
      [piRuntime.start > fold.start, piRuntime.start < fold.end,
       /<legend>Pi tools<\/legend>/.test(piRuntime.text)],
      [true, true, true]);
check("...whose rows are generated, so the markup names nothing in it",
      named(piRuntime.text), []);
check("...and which carries the list and the hint the JS writes into",
      ["new-pi-tools", "new-pi-runtime-hint"].map((i) => ids(piRuntime.text).includes(i)),
      [true, true]);
check("the Pi fieldset is hidden until Pi is selected",
      /class="harness-runtime hidden"/.test(piRuntime.text), true);

/* ---- the fold's membership IS the inheritance list ---- */
function sliceConst(name) {
  const start = src.indexOf(`const ${name} =`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const end = src.indexOf(";", src.indexOf("]", start));
  return src.slice(start, end + 1);
}
const INHERITS = new Function(
  `${sliceConst("SPAWN_INHERITS")}; return SPAWN_INHERITS;`)();
const PROMOTED = new Function(
  `${sliceConst("RUNTIME_PROMOTED")}; return RUNTIME_PROMOTED;`)();
/* The score goal is the one row inside the fold that is not part of the
   inheritance. It is a session setting the daemon answers for every session
   the same way (score_goal_default), it is sent on a create and on a spawn
   alike, and the spawn policy never gates it — so the fold's face may always
   speak for it. Named here rather than waved through by a loose comparison,
   so a second such row cannot arrive without this line changing. */
// The window keep-warm (claunch-uz50d) is the second: a per-session answer
// whose default the template/profile env gives, and no child inherits it.
const FOLD_SETTINGS = ["score_goal", "window_keepwarm"];
check("the fold's only non-inherited rows are the session settings",
      named(fold.text).filter((k) => !INHERITS.includes(k)), FOLD_SETTINGS);
/* The partition, both ways round: nothing inherited went missing in the
   move, and nothing was copied into both halves. */
check("the fold plus the promoted rows are exactly what a child inherits",
      [...named(fold.text).filter((k) => !FOLD_SETTINGS.includes(k)),
       ...PROMOTED].sort(),
      INHERITS.slice().sort());
check("nothing promoted is still in the fold",
      PROMOTED.filter((k) => named(fold.text).includes(k)), []);
check("...and everything promoted is genuinely inherited",
      PROMOTED.filter((k) => !INHERITS.includes(k)), []);
/* Promotion took the rows to two fences, not one: the credential pair (and
   what qualifies it) to "Runs as", the directory to "Where it works" at the
   top of the form. Between them they must account for the whole list, or a
   name was added to RUNTIME_PROMOTED without the markup moving. */
/* The runs-as fence carries one answer that no child inherits: the automatic
   key switch (claunch-d2t79). It is the operator's answer about this
   session's own faults, and the spawn policy neither hands it back nor takes
   it away — so it is named here rather than left to a loose filter, the way
   FOLD_SETTINGS names the score goal, and it is subtracted below before the
   two fences are compared with RUNTIME_PROMOTED. */
const RUNTIME_SETTINGS = ["auto_key_switch"];
check("the runs-as fence's only non-inherited row is the key switch",
      named(runsOn.text).filter((k) => !INHERITS.includes(k)), RUNTIME_SETTINGS);
check("the promoted rows are the ones the markup hoisted",
      PROMOTED.slice().sort(),
      [...named(runsOn.text), ...named(where.text)]
        .filter((k) => INHERITS.includes(k)).sort());

/* ---- every field Create reads is still on the form ---- */
function sliceFrom(marker) {
  const start = src.indexOf(marker);
  if (start < 0) throw new Error(`cannot locate ${marker} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${marker}`);
}
const submit = sliceFrom('$("new-session").addEventListener("submit"');
const read = [...new Set(
  [...submit.matchAll(/\bf\.(\w+)\.(?:value|checked)\b/g)].map((m) => m[1])
)].sort();
const present = named(form.text).slice().sort();
check("Create reads nothing the form does not offer",
      read.filter((k) => !present.includes(k)), []);
check("...and it does read a fair few of them", read.length > 8, true);
check("standalone Create recombines Profile and Harness for the API",
      /profile:\s*newProfileSelector\(f\)/.test(submit), true);
check("standalone Create sends the selected model",
      /body\.model = f\.model\.value/.test(submit), true);
check("standalone Codex Create serializes its specialised checkboxes",
      /harnessName === "codex"/.test(submit) &&
        /codexRuntimeArgs\(/.test(submit) &&
        /f\.codex_yolo\.checked/.test(submit) &&
        /f\.codex_sandbox\.checked/.test(submit), true);
check("standalone Claude Create retains its own permission checkbox",
      /harnessName === "claude"/.test(submit) &&
        /f\.skip_permissions\.checked/.test(submit), true);
check("standalone Claude Create sends its auto-compact, tool-search and surface answers as env",
      /newClaudeCompactEnv\(f\)/.test(submit) &&
        /newClaudeToolSearchEnv\(f\)/.test(submit) &&
        /newClaudeMcpSurfaceEnv\(f\)/.test(submit) &&
        /\{ \.\.\.compactEnv, \.\.\.toolSearchEnv, \.\.\.surfaceEnv \}/.test(submit) &&
        /body\.env = env/.test(submit),
      true);
/* An absent key is the profile default, so the ticks are read through the
   override helper — the one that answers undefined while they still say
   what the seeding said — and `[]` has to survive as itself. */
check("standalone Pi Create sends its tool ticks only once they differ",
      /harnessName === "pi"/.test(submit) &&
        /newPiToolsOverride\(f\)/.test(submit) &&
        /if \(tools !== undefined\) body\.tools = tools/.test(submit), true);
check("Create marks the request as pending before posting",
      /createBusy = true/.test(submit) && /setCreatePending\(f, true, parent\)/.test(submit),
      true);
check("Create restores the control after a response or request failure",
      /finally\s*\{[\s\S]*createBusy = false;[\s\S]*setCreatePending\(f, false, parent\)/.test(submit),
      true);
check("the create form provides an announced pending status",
      /id="create-status"/.test(html) && /role="status"/.test(html) &&
        /aria-live="polite"/.test(html), true);

/* ---- the tick has to reach the request ----
   `renderSessionForm` disables every control whose name is not in the mode's
   `editable`, and `sessionFormPayload` keeps only the names in its `payload`.
   A row named in neither is drawn, can be read by the submit handler, and
   still arrives as nothing — which is how the automatic key switch shipped on
   this form once (claunch-d2t79 review). Both tabs ask it: a created session
   and a spawned child each keep their own answer. */
const formConfig = new Function(
  `${sliceFrom("function sessionFormConfig(")}; return sessionFormConfig;`)();
const formPayload = new Function("sessionFormConfig",
  `${sliceFrom("function sessionFormPayload(")}; return sessionFormPayload;`)(formConfig);
check("the automatic key switch is editable on both tabs",
      ["new", "spawn"].map((m) => formConfig(m).editable.includes("auto_key_switch")),
      [true, true]);
check("...and its tick survives the payload filter on both tabs",
      ["new", "spawn"].map((m) => formPayload(m, { auto_key_switch: true }).auto_key_switch),
      [true, true]);

/* The first thread's three rows (claunch-m21yg) have the same shape of
   failure: named in neither `editable` nor `payload`, they are drawn, typed
   into, and arrive as nothing — a session created without the conversation
   the form asked for, and no error anywhere. */
const THREAD_KEYS = ["thread_title", "thread_text", "thread_guests"];
check("the first thread's rows are editable on both tabs",
      ["new", "spawn"].map((m) => THREAD_KEYS.every((k) => formConfig(m).editable.includes(k))),
      [true, true]);
check("...and they survive the payload filter on both tabs",
      ["new", "spawn"].map((m) => {
        const out = formPayload(m, { thread_title: "t", thread_text: "hi", thread_guests: ["s2"] });
        return THREAD_KEYS.every((k) => out[k] !== undefined);
      }),
      [true, true]);
check("...and the guests are sent as a list, not the comma row",
      /body\.thread_guests = guests/.test(submit) && /threadGuestNames\(/.test(src), true);
const SPENT = new Function(`${sliceConst("SESSION_FORM_SPENT")}; return SESSION_FORM_SPENT;`)();
check("...and the rows are spent with the launch that used them",
      THREAD_KEYS.every((k) => SPENT.includes(k)), true);

/* The board's own rule, read out of the submit handler: "new" is the absence
   of both keys. A request that says nothing gets an issue minted from its
   task, which is what every client written before this row still sends — so
   the default answer must produce exactly that request. */
check("only the non-default answers put a board key on the request",
      [/body\.beads = false/.test(submit),
       /body\.beads = "none-auto"/.test(submit),
       /body\.issue = f\.issue\.value/.test(submit),
       /body\.beads = true/.test(submit)],
      [true, true, true, false]);

/* "existing" with nothing picked is its own answer (claunch-5p2j4): sending
   no key there read as "new" and minted an issue from the task for work
   that already had one. */
check("an existing answer with no pick says so instead of sending nothing",
      /else body\.beads = "existing-pending"/.test(submit), true);

/* ...and the text rides only under "new". Sent beside "existing" or "none"
   it is a contradiction the daemon refuses outright (beads.check_request),
   so a form that always attached it would turn the other two answers into
   400s the moment somebody typed in the box and changed their mind. */
check("the issue text is sent only under the answer that mints",
      /beads === "new" && f\.issue_text\.value/.test(submit), true);

/* ---- the board row, against stubs ----
   The whole reason this row exists is that picking an issue somebody is
   already working means something different from picking a free one, and the
   difference is invisible until a session has been created on it. So the two
   things pinned here are: the picker says "would JOIN" on the rows the daemon
   marked held, and the hint under it spells out what that costs. */
{
  const issueSel = {
    value: "", innerHTML: "", options: [],
    appendChild(o) { this.options.push(o); },
    /* The renderer rebuilds the row from nothing each time — the popup
       would otherwise keep the previous search's rows. The harness has to
       honour the same reset the browser does. */
    set innerHTML(v) { if (v === "") this.options.length = 0; },
  };
  const hintBox = { textContent: "", classList: cls() };
  const rowBox = { classList: cls() };
  const textBox = { classList: cls() };
  const bf = { beads: { value: "new" }, issue: issueSel,
               issue_text: { value: "" } };
  const bctx = {};
  new Function("exports", "$", "Option", "issuesCache", "issuesError",
    "issuesRead", "issueFilter",
    // The seeded-issue hold the renderer applies its preset from.
    // Nothing here seeds one, so it starts empty — the state every
    // ordinary fill runs in.
    "let pendingSeedIssue = '';\n" +
    sliceFrom("function issueSearchMatches(") + "\n" +
    sliceFrom("function beadsMode()") + "\n" +
    sliceFrom("function syncBeadsRow()") + "\n" +
    sliceFrom("function renderIssueOptions()") + "\n" +
    "exports.mode = beadsMode;\n" +
    "exports.sync = syncBeadsRow;\n" +
    "exports.render = renderIssueOptions;\n" +
    "exports.setFilter = (v) => { issueFilter = v; };\n")(
    bctx,
    (id) => ({ "new-session": bf, "new-issue-row": rowBox,
               "new-issue-text-row": textBox,
               "new-issue-hint": hintBox }[id] || null),
    function Opt(text, value) { return { text, value }; },
    [
      { id: "cl-1", title: "wire the rail", status: "open", held_by: null },
      { id: "cl-2", title: "the leader's own", status: "in_progress",
        held_by: "lead" },
    ],
    "",
    true, "");

  bctx.render();
  check("the picker leads with an unchosen row, then the board's",
        issueSel.options.map((o) => o.value), ["", "cl-1", "cl-2"]);
  check("a free issue reads as itself",
        issueSel.options[1].text, "cl-1  wire the rail [open]");
  check("an issue somebody holds says who, and what picking it would do",
        issueSel.options[2].text,
        "cl-2  the leader's own [in_progress] — held by lead, would JOIN");

  /* The search box: the same list, narrowed. An id, a word of the title, a
     status, an assignee or a holder may all be searched, and every term
     must hit. The lead row reports the breadth of the narrowing so an open
     popup does not read its depth as the board's size. */
  bctx.setFilter("rail");
  bctx.render();
  check("a search narrows the picker to the matches",
        issueSel.options.map((o) => o.value), ["", "cl-1"]);
  check("...and the lead row says how many of the board matched",
        issueSel.options[0].text, "(1 of 2 match)");
  bctx.setFilter("lead");
  bctx.render();
  check("a search can find the holder as well as the id",
        issueSel.options.map((o) => o.value), ["", "cl-2"]);
  bctx.setFilter("CL-1  wire");
  bctx.render();
  check("every term must hit — case-blind, on id and title alike",
        issueSel.options.map((o) => o.value), ["", "cl-1"]);
  bctx.setFilter("zzz");
  bctx.render();
  check("a dead end says so and offers nothing to pick",
        [issueSel.options.map((o) => o.value), issueSel.options[0].text],
        [[""], `(no issue matches "zzz")`]);
  bctx.setFilter("");
  bctx.render();
  check("clearing the search gives the whole board back",
        issueSel.options.map((o) => o.value), ["", "cl-1", "cl-2"]);

  check("the picker is hidden while the answer is 'new'",
        [rowBox.classList.has("hidden"), hintBox.classList.has("hidden")],
        [true, true]);
  check("...and the text box, which belongs to that answer, is not",
        textBox.classList.has("hidden"), false);

  bf.beads.value = "existing";
  bf.issue.value = "cl-1";
  bctx.sync();
  check("choosing a free issue opens the row and warns about nothing",
        [rowBox.classList.has("hidden"), hintBox.classList.has("hidden")],
        [false, true]);
  /* Hidden, not cleared. Somebody who writes a specification, tries the
     other two answers and comes back must find their words still there —
     a box that emptied itself would lose them without ever saying so. */
  bf.issue_text.value = "make the rail answer";
  bctx.sync();
  check("the text box closes under the other answers, keeping what was typed",
        [textBox.classList.has("hidden"), bf.issue_text.value],
        [true, "make the rail answer"]);
  bf.beads.value = "none";
  bctx.sync();
  check("...and under 'no issue' too",
        [textBox.classList.has("hidden"), rowBox.classList.has("hidden")],
        [true, true]);
  /* Its twin answers the same question about the board and the opposite one
     about the session, so it folds the same two rows. */
  bf.beads.value = "none-auto";
  bctx.sync();
  check("...and under the auto half of it, which folds the same two rows",
        [textBox.classList.has("hidden"), rowBox.classList.has("hidden"),
         bf.issue_text.value],
        [true, true, "make the rail answer"]);
  bf.beads.value = "existing";

  bf.issue.value = "cl-2";
  bctx.sync();
  check("choosing a held one spells out that it is a JOIN, not a takeover",
        [hintBox.classList.has("hidden"),
         /lead is assigned to cl-2/.test(hintBox.textContent),
         /JOINS it/.test(hintBox.textContent),
         /assignment stays put/.test(hintBox.textContent)],
        [false, true, true, true]);

  /* An empty list means two different things and only one of them is worth
     saying: the board answered and has nothing, or the fetch is still in
     flight. Saying "no open issue" during the second is telling somebody
     something false about their board. */
  for (const [read, hidden] of [[false, true], [true, false]]) {
    const box = { textContent: "", classList: cls() };
    const ctx2 = {};
    new Function("exports", "$", "issuesCache", "issuesError", "issuesRead",
      [sliceFrom("function beadsMode()"),
       sliceFrom("function syncBeadsRow()"),
       "exports.sync = syncBeadsRow;"].join("\n"))(
      ctx2,
      (id) => ({ "new-session": { beads: { value: "existing" },
                                  issue: { value: "" },
                                  issue_text: { value: "" } },
                 "new-issue-row": { classList: cls() },
                 "new-issue-text-row": { classList: cls() },
                 "new-issue-hint": box }[id] || null),
      [], "", read);
    ctx2.sync();
    check(`an empty board ${read ? "that answered says so" : "mid-fetch says nothing"}`,
          box.classList.has("hidden"), hidden);
  }
}

/* ---- the Pi tools panel, against stubs ----
   The rows are generated from harnessDetails.pi.tools and seeded from the
   selected profile's default (profile_details[].tools). What is pinned: the
   panel is up for pi and down for everything else, the seeding follows the
   profile, the override is silent until a tick moves — and `[]` is an answer. */
{
  const piPanel = { classes: new Set(["hidden"]), classList: null };
  piPanel.classList = {
    contains: (c) => piPanel.classes.has(c),
    toggle: (c, on) => (on ? piPanel.classes.add(c) : piPanel.classes.delete(c)),
  };
  const piList = { kids: [], appendChild(k) { piList.kids.push(k); return k; },
                   set innerHTML(v) { if (v === "") piList.kids.length = 0; } };
  const piHint = { textContent: "" };
  const pf = { profile: { value: "nc" }, harness: { value: "pi" },
               args: { disabled: false } };
  const pdetails = { "nc:pi": { name: "nc:pi", harness: "pi", tools: ["full_read"] } };
  const pctx = {};
  new Function("exports", "$", "document", "spawnParent", "profileDetails",
    "let newProfileOptions = [];\n" +
    sliceFrom("function baseProfileName(") +
    sliceFrom("function spawnProfileSelector(") +
    sliceFrom("function newProfileUi(") +
    sliceFrom("function newProfileSelector(") +
    sliceFrom("function newProfileDetail(") +
    sliceFrom("function ensureNewPiTools(") +
    sliceFrom("function piToolsDefault(") +
    sliceFrom("function newPiToolsChecked(") +
    sliceFrom("function piToolsText(") +
    sliceFrom("function seedNewPiTools(") +
    sliceFrom("function newPiToolsOverride(") +
    sliceFrom("function renderNewPiRuntime(") +
    "\nexports.render = renderNewPiRuntime;\n" +
    "exports.override = newPiToolsOverride;\n")(
    pctx,
    (id) => ({ "new-pi-runtime": piPanel, "new-pi-tools": piList,
               "new-pi-runtime-hint": piHint }[id] || null),
    { createElement: (tag) => ({ tag, kids: [], checked: false, disabled: false,
                                 textContent: "",
                                 appendChild(k) { this.kids.push(k); return k; },
                                 append(...ks) { this.kids.push(...ks); } }) },
    () => null, pdetails);
  const PI = { tools: ["full_read"] };

  pctx.render(pf, "claude", {}, null);
  check("the Pi panel is down for claude", piPanel.classes.has("hidden"), true);
  pctx.render(pf, "codex", {}, null);
  check("...and for codex", piPanel.classes.has("hidden"), true);

  pctx.render(pf, "pi", PI, null);
  check("...and up for pi, with one generated row per declared tool",
        [piPanel.classes.has("hidden"), piList.kids.length,
         pf._piToolInputs.map((t) => t.input.name)],
        [false, 1, ["pi_tool_full_read"]]);
  check("the row starts ticked because the profile default lists it",
        [pf._piToolInputs[0].input.checked, piHint.textContent],
        [true, "builtin tools: full_read"]);
  check("ticks that still say the default are no override",
        pctx.override(pf), undefined);
  pf._piToolInputs[0].input.checked = false;
  pctx.render(pf, "pi", PI, null);
  check("a re-render does not put the seeding back over the tick",
        pf._piToolInputs[0].input.checked, false);
  check("unticking every tool is the empty list, not nothing",
        [pctx.override(pf), piHint.textContent], [[], "no builtin tools"]);

  /* A profile whose switches turn the tool off seeds it unticked; ticking
     it is then the override. */
  pf.profile.value = "off";
  pdetails["off:pi"] = { name: "off:pi", harness: "pi", tools: [] };
  pctx.render(pf, "pi", PI, null);
  check("a profile default that turns the tool off seeds it unticked",
        [pf._piToolInputs[0].input.checked, pctx.override(pf)],
        [false, undefined]);
  pf._piToolInputs[0].input.checked = true;
  check("...and ticking it is the list that travels",
        pctx.override(pf), ["full_read"]);

  /* No `tools` on the row at all (an older daemon): every declared tool. */
  pf.profile.value = "old";
  pdetails["old:pi"] = { name: "old:pi", harness: "pi" };
  pctx.render(pf, "pi", PI, null);
  check("a row without the field falls back to the whole declaration",
        pf._piToolInputs[0].input.checked, true);
}

/* ---- renderRuntimeSummary ---- */
const sumBox = { textContent: "" };
function ctl(v) { return { value: v, checked: false, disabled: false }; }
const f = {
  profile: ctl(""), model: ctl(""), borrow: ctl(""),
  null_token: ctl(""), args: ctl(""), resume: ctl(""), parent: ctl(""),
  score_goal: ctl(""),
  cwd: { value: "", disabled: false, selectedIndex: 0,
         options: [{ text: "(daemon cwd)" }] },
};
let parentSession = null;
const claudeRuntimePanel = {
  hidden: true,
  classList: { contains: (c) => c === "hidden" ? claudeRuntimePanel.hidden : false },
};
const ctx = {};
new Function("exports", "$", "spawnParent", "PICKER",
  sliceFrom("function newClaudeToolSearchValue(") +
  sliceFrom("function newClaudeMcpSurfaceValue(") +
  sliceFrom("function newCompactWindow(") +
  sliceFrom("function borrowIsOwnToken(") +
  sliceFrom("function renderRuntimeSummary()") +
  "\nexports.render = renderRuntimeSummary;\n")(
  ctx,
  (id) => (id === "new-runtime-sum" ? sumBox
    : id === "new-session" ? f
    : id === "new-claude-runtime" ? claudeRuntimePanel : null),
  () => parentSession,
  "@picker");

/* On arrival every folded row is at its default, so there is nothing the
   reader cannot already see, and the line says nothing. A bare "—" here
   would be a label pointing at nothing. */
ctx.render();
check("a form at its defaults leaves the line empty",
      sumBox.textContent, "");

/* The promoted rows have labelled controls of their own now — the profile
   pair in "Runs as", the directory at the top of the form. Repeating either
   here would put the same value on screen twice, written by two different
   code paths, which is how the two come to disagree. */
f.profile.value = "nc";
f.cwd.options = [{ text: "(daemon cwd)" },
                 { text: "launcher — F:/works/claude-launcher" }];
f.cwd.selectedIndex = 1;
ctx.render();
check("neither promoted row is repeated on the fold's face",
      sumBox.textContent, "");

f.borrow.value = "work";
f.null_token.checked = true;
f.args.value = "--verbose";
f.resume.value = "@picker";
ctx.render();
check("the folded rows are named once they are set",
      sumBox.textContent,
      "— borrow work · --null · resume (picker) · +args");

f.resume.value = "lead";
ctx.render();
check("a named conversation is named",
      sumBox.textContent.endsWith("resume lead · +args"), true);

/* A child whose policy opens nothing: every folded row is the parent's, and
   the values the form happens to be holding say nothing about what would be
   created. Naming them would be the fold's face lying about what it hides. */
parentSession = { name: "lead" };
for (const k of INHERITS) if (f[k]) f[k].disabled = true;
ctx.render();
check("a fully locked child names its parent and nothing else",
      sumBox.textContent, "— inherited from lead");

/* A child whose policy hands three rows back, two of them promoted. Only
   the folded one speaks: a promoted row is on the face of the form with a
   label of its own, and which rows are shut is the parent hint's job. */
f.profile.disabled = false;
f.cwd.disabled = false;
f.borrow.disabled = false;
ctx.render();
check("only the open FOLDED rows speak for a child",
      sumBox.textContent, "— lead's setup · borrow work");

/* The own-token answer names the SELECTED profile as its own lender, and
   that is what the row starts on for a child given a profile of its own
   (syncNewBorrowOptions). It agrees with the Profile row above, so calling
   it a borrow on the face would say the credential belongs to somebody
   else. */
f.borrow.value = f.profile.value;
ctx.render();
check("a child on its own profile's token is not announced as a borrow",
      sumBox.textContent, "— inherited from lead");
f.borrow.value = "work";

/* Back to a session of its own: every row speaks again, disables and all —
   the create form's own greying (a non-claude harness) is not the policy's. */
parentSession = null;
ctx.render();
check("with no parent every folded row speaks again",
      sumBox.textContent,
      "— borrow work · --null · resume lead · +args");

/* The score goal lives in the fold now. A shut fold is where a ticked box
   would otherwise go unseen, so the face names it like any other set row. */
f.score_goal.checked = true;
ctx.render();
check("a tracked score goal is named on the fold's face",
      sumBox.textContent.endsWith("+args · score goal"), true);
f.score_goal.checked = false;

/* MCP surface is a Claude runtime row: switching to a codex/pi profile hides
   the Claude panel while its select keeps its old value. The create sends no
   CLAUNCH_MCP_SURFACE for those harnesses, so the summary must drop the bit
   with the panel rather than name a setting that will not travel. */
f.skip_permissions = ctl("");
f.auto_compact = ctl("");
f.auto_compact.checked = true;
f.enable_tool_search = ctl("");
f.mcp_surface = ctl("eco");
claudeRuntimePanel.hidden = false;
ctx.render();
check("an open Claude panel names the selected MCP surface",
      sumBox.textContent,
      "— borrow work · --null · resume lead · +args · MCP surface eco");
claudeRuntimePanel.hidden = true;
ctx.render();
check("...and a hidden Claude panel drops it for another harness",
      sumBox.textContent,
      "— borrow work · --null · resume lead · +args");
f.mcp_surface.value = "";

/* Served against a page that predates the fold (a daemon serving older
   assets), the summary has nowhere to go — and must not take the form
   down with it. */
const bare = {};
new Function("exports", "$", "spawnParent", "PICKER",
  sliceFrom("function borrowIsOwnToken(") +
  sliceFrom("function renderRuntimeSummary()") +
  "\nexports.render = renderRuntimeSummary;\n")(
  bare, () => null, () => null, "@picker");
let threw = false;
try { bare.render(); } catch { threw = true; }
check("no summary line is a no-op, not a crash", threw, false);

/* ---- the wiring, not just the rules ----
   Both rules above read `.disabled`, which only means anything AFTER the
   spawn policy has been applied — and syncSpawnMode is what applies it. A
   browser caught this the stubs could not: the summary was rendered from
   syncForkAvailability alone, which on a child runs BEFORE the policy, so
   picking a parent left the line reporting the create form's own values
   forever. The rules are checked in isolation below; that they are reached
   from the one place that knows the answer is checked here. */
const spawnMode = sliceFrom("function syncSpawnMode()");
check("child mode re-renders the summary where the policy has just spoken",
      /renderRuntimeSummary\(\)/.test(spawnMode), true);
check("...and asks the fold whether anything inside became the operator's",
      /syncRuntimeFold\(/.test(spawnMode), true);

/* ---- syncRuntimeFold ---- */
/* The fold is shut by default. That is right while everything inside it is
   the parent's, and wrong the moment the spawn policy hands a row back: an
   unlocked row folded away is a decision the operator cannot see is theirs.
   The rule opens the fold for that — and must not fight the operator, since
   syncSpawnMode runs on every two-second poll. */
const foldBox = { open: false };
const g = {};
for (const k of INHERITS) g[k] = { disabled: true };
const foldCtx = {};
new Function("exports", "$", "SPAWN_INHERITS", "RUNTIME_PROMOTED",
  "let runtimeFoldOpenedFor = null;\n" + sliceFrom("function syncRuntimeFold(") +
  "\nexports.sync = syncRuntimeFold;\n")(
  foldCtx, (id) => (id === "new-runtime" ? foldBox : null), INHERITS,
  PROMOTED);

foldCtx.sync(g, null);
check("a session of its own never opens the fold", foldBox.open, false);

foldCtx.sync(g, { name: "lead" });
check("a child whose policy opens nothing leaves the fold shut",
      foldBox.open, false);

/* A promoted row is not the fold's business: it is already on screen and
   already labelled, so handing it back is not news the fold has to break
   open for — and doing so would show the operator a set of rows that stayed
   the parent's. */
g.profile.disabled = false;
foldCtx.sync(g, { name: "lead" });
check("unlocking a promoted row does not spring the fold", foldBox.open, false);

g.borrow.disabled = false;
foldCtx.sync(g, { name: "lead" });
check("a FOLDED row the policy handed back opens the fold", foldBox.open, true);

/* The operator shuts it. The poll comes round again with the same parent and
   the same unlocks — and must leave it shut. */
foldBox.open = false;
foldCtx.sync(g, { name: "lead" });
foldCtx.sync(g, { name: "lead" });
check("the poll does not re-open a fold the operator shut",
      foldBox.open, false);

/* A different unlock set is new information, so it opens again. */
g.args.disabled = false;
foldCtx.sync(g, { name: "lead" });
check("a policy that opens another row is new information",
      foldBox.open, true);

/* So is a different parent. */
foldBox.open = false;
foldCtx.sync(g, { name: "other" });
check("so is a different parent", foldBox.open, true);

/* Leaving child mode never shuts it — the operator is looking at rows that
   are theirs again. */
foldCtx.sync(g, null);
check("clearing the parent leaves the fold as the operator had it",
      foldBox.open, true);

/* ...and having left, coming back to the same parent is new information
   again rather than a state the latch still remembers. */
foldBox.open = false;
foldCtx.sync(g, { name: "other" });
check("returning to a parent opens it again", foldBox.open, true);

/* A page that predates the fold has no element to open. */
const bareFold = {};
new Function("exports", "$", "SPAWN_INHERITS", "RUNTIME_PROMOTED",
  "let runtimeFoldOpenedFor = null;\n" + sliceFrom("function syncRuntimeFold(") +
  "\nexports.sync = syncRuntimeFold;\n")(
  bareFold, () => null, INHERITS, PROMOTED);
let foldThrew = false;
try { bareFold.sync(g, { name: "lead" }); } catch { foldThrew = true; }
check("no fold element is a no-op, not a crash", foldThrew, false);

/* ---- renderProfileHint ---- */
/* Promoting the Profile row answers "which profile" and leaves "on whose
   token" in the fold. This line is what closes that gap, so each of the
   three cases is pinned — and so is its silence, because a hint that is
   always up is a hint nobody reads on the one launch where it matters. */
const hintBox = { textContent: "", classes: new Set(["hidden"]),
                  classList: null };
hintBox.classList = {
  toggle: (name, on) => { if (on) hintBox.classes.add(name);
                          else hintBox.classes.delete(name); },
};
/* The Runs-as recommendation under the four rows: a second line, drawn from
   the same call, about a different subject (whose service the permission
   classifier is billed to). */
const providerBox = { textContent: "", classes: new Set(["hidden"]),
                      classList: null };
providerBox.classList = {
  toggle: (name, on) => { if (on) providerBox.classes.add(name);
                          else providerBox.classes.delete(name); },
};
const h = {
  profile: ctl("nc"), harness: ctl("claude"),
  borrow: ctl(""), null_token: ctl(""), skip_permissions: ctl(""),
};
const details = {};
let hintParent = null;
const hintCtx = {};
new Function("exports", "$", "spawnParent", "profileDetails",
  "let newProfileOptions = [], profileCompactProblems = {};\n" +
  'const ANTHROPIC_SERVICE = "anthropic";\n' +
  // The usage readout is drawn from the same row and by its own harness
  // (formusage_check.js); here it is only a neighbour that must not throw
  // when the hint is run on its own.
  "function renderNewUsage() {}\n" +
  sliceFrom("function baseProfileName(") +
  sliceFrom("function spawnProfileSelector(") +
  sliceFrom("function newProfileUi(") +
  sliceFrom("function newProfileSelector(") +
  sliceFrom("function newProfileDetail(") +
  sliceFrom("function newProfileHarnessName(") +
  sliceFrom("function profileHarnessLabel(") +
  sliceFrom("function borrowIsOwnToken(") +
  sliceFrom("function providerOwner(") +
  sliceFrom("function renderProviderHint(") +
  sliceFrom("function renderProfileHint()") +
  "\nexports.hint = renderProfileHint;\n")(
  hintCtx,
  (id) => (id === "profile-hint" ? hintBox
    : id === "new-provider-hint" ? providerBox
      : id === "new-session" ? h : null),
  () => hintParent, details);

const shown = () => (hintBox.classes.has("hidden") ? "" : hintBox.textContent);
const recommended = () =>
  (providerBox.classes.has("hidden") ? "" : providerBox.textContent);

hintCtx.hint();
check("an ordinary profile says nothing at all", shown(), "");

/* The harness a profile selects is not installed here: the read-only row
   beside it prints the program's name, which reads like everything is fine
   right up to the session failing to boot. */
details.nc = { name: "nc", harness: "claude", harness_available: false };
hintCtx.hint();
check("a harness this machine lacks is said out loud",
      /not installed on this machine/.test(shown()), true);

details.nc.harness_available = true;
hintCtx.hint();
check("...and stops being said once it is there", shown(), "");

/* --borrow and --null are the two rows that make the promoted answer
   incomplete: the profile named is real, the credential is somebody else's
   or nobody's. */
h.borrow.value = "work";
hintCtx.hint();
check("borrowing names both halves — whose token, whose config",
      [/work's token/.test(shown()), /stay nc\/claude's/.test(shown())],
      [true, true]);

h.null_token.checked = true;
hintCtx.hint();
check("--null outranks borrow, which the daemon refuses together",
      /no token at all/.test(shown()), true);

h.null_token.checked = false;
h.borrow.value = "";
hintCtx.hint();
check("clearing them clears the line", shown(), "");

/* On a child, a row the spawn policy locked is the parent's — the same rule
   the summary line follows. Reporting a greyed borrow here would tell the
   operator a credential arrangement nobody chose. */
hintParent = { name: "lead" };
h.borrow.value = "work";
h.borrow.disabled = true;
hintCtx.hint();
check("a locked row on a child says nothing", shown(), "");

h.borrow.disabled = false;
hintCtx.hint();
check("...and speaks again once the policy hands it back",
      /work's token/.test(shown()), true);

/* The own-token answer names the profile the row above already names, and
   it is what the row starts on for a child given a profile of its own. No
   credential belongs to anybody else, so there is no gap left to close. */
h.borrow.value = h.profile.value;
hintCtx.hint();
check("a child on its own profile's token has no borrow to report",
      shown(), "");

/* A profile error the daemon reported (lineage.LineageError, api.py) beats
   the harness line: it is the reason the harness is unknown. */
h.borrow.value = "";
hintParent = null;
details.nc = { name: "nc", harness: "?", harness_available: false,
               error: "profile nc: broken lineage" };
hintCtx.hint();
check("a broken profile reports its own error, not a guess at the harness",
      shown(), "nc/claude: profile nc: broken lineage");

/* ---- renderProviderHint ---- */
/* The runs-as rows recommend one thing by themselves: on the claude harness
   a provider that is not Claude's own still has the permission classifier
   billed to Claude, and skip permissions — a row INSIDE the fold — is the
   switch that avoids it. The line has to say so without the fold open, and
   has to stay quiet everywhere the advice does not apply, so both halves are
   pinned here. */
details.nc = { name: "nc", harness: "claude", harness_available: true,
               provider: "claude", provider_service: "anthropic" };
h.skip_permissions.checked = false;
details.fw = { name: "fw", harness: "claude", harness_available: true,
               provider: "fireworks", provider_service: "custom" };
h.profile.value = "fw";
hintCtx.hint();
check("a third-party provider recommends the switch, and names the provider",
      [/fireworks/.test(recommended()), /Skip permissions is recommended/.test(recommended())],
      [true, true]);
check("...and says where the switch lives",
      /How it runs ▸ Claude runtime/.test(recommended()), true);
check("...without disturbing the profile line it sits above", shown(), "");

/* The Claude provider (nc, sr) and the built-in default are Anthropic's own
   service: the classifier is part of the usage those profiles spend, so
   there is nothing extra to warn about. */
h.profile.value = "nc";
details.nc.provider = "claude";
details.nc.provider_service = "anthropic";
hintCtx.hint();
check("Claude's own service recommends nothing", recommended(), "");
details.nc.provider = "default";
hintCtx.hint();
check("...and neither does the built-in default provider", recommended(), "");
details.nc.provider = "claude";

/* Once the answer is taken the recommendation is spent. */
h.profile.value = "fw";
h.skip_permissions.checked = true;
hintCtx.hint();
check("a ticked skip-permissions box ends the recommendation", recommended(), "");
h.skip_permissions.checked = false;

/* A harness other than claude has no Claude Code classifier to bill. */
h.harness.value = "pi";
hintCtx.hint();
check("another harness has nothing billed to Claude", recommended(), "");
h.harness.value = "claude";

/* Borrowing somebody else's background replaces the provider as well as the
   token (modelIdsInPlay's rule), so the advice follows the LENDER, not the
   profile the row above names. */
h.profile.value = "nc";
h.borrow.value = "fw";
hintCtx.hint();
check("a borrow from a third-party profile is recommended on that provider",
      /fireworks/.test(recommended()), true);
h.borrow.value = "";

/* On a child the spawn policy owns the row when it is shut: the fold says it
   is inherited and the parent hint says why, so a recommendation this form
   cannot act on is noise. */
h.profile.value = "fw";
hintParent = { name: "lead", profile: "fw", harness: "claude" };
h.skip_permissions.disabled = true;
hintCtx.hint();
check("a locked skip-permissions row is the parent's, not a recommendation",
      recommended(), "");
h.skip_permissions.disabled = false;
hintCtx.hint();
check("...and the line returns once the policy hands the row back",
      /fireworks/.test(recommended()), true);
/* With no profile of its own a child runs as its parent: the provider is the
   parent's, and the line still has to be right about it. */
h.profile.value = "";
hintCtx.hint();
check("a child with no profile answers with the parent's provider",
      /fireworks/.test(recommended()), true);
hintParent = null;
h.profile.value = "nc";

/* A row from a daemon that predates the two fields says nothing rather than
   guessing that the provider is Claude's. */
details.old = { name: "old", harness: "claude", harness_available: true };
h.profile.value = "old";
hintCtx.hint();
check("an older daemon's row draws no recommendation", recommended(), "");
h.profile.value = "nc";

/* Served against a page that predates the row, like every other rule here. */
const bareHint = {};
new Function("exports", "$", "spawnParent", "profileDetails",
  "let newProfileOptions = [], profileCompactProblems = {};\n" +
  'const ANTHROPIC_SERVICE = "anthropic";\n' +
  sliceFrom("function baseProfileName(") +
  sliceFrom("function spawnProfileSelector(") +
  sliceFrom("function newProfileUi(") +
  sliceFrom("function newProfileSelector(") +
  sliceFrom("function newProfileDetail(") +
  sliceFrom("function newProfileHarnessName(") +
  sliceFrom("function profileHarnessLabel(") +
  sliceFrom("function borrowIsOwnToken(") +
  sliceFrom("function providerOwner(") +
  sliceFrom("function renderProviderHint(") +
  sliceFrom("function renderProfileHint()") +
  "\nexports.hint = renderProfileHint;\n")(
  bareHint, () => null, () => null, {});
let hintThrew = false;
try { bareHint.hint(); } catch { hintThrew = true; }
check("no hint element is a no-op, not a crash", hintThrew, false);

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("newform_check: ok");
