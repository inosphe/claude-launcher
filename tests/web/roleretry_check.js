/* The Role list survives a daemon restart (claunch-nejiu).

   The New session form reads its role vocabulary from the daemon. After a
   restart the first read lands while the daemon is still coming up, and the
   row used to answer that one failure by painting "(no roles available)" and
   stopping there: the list stayed gone until the modal was closed and
   reopened. The boot that follows a restart does re-read it, but the form is
   often already open, so what the operator saw was a dead row.

   Two rules now hold the row, and this harness runs the real functions
   (refreshRoles, readRoles, renderRoleReload, rememberRolePick, the reload
   button's own handler) against a stub DOM and a controllable api():

   - A failed read schedules the next one. The chain doubles its wait, stops
     after the last one instead of retrying forever, and any new refresh
     (a mesh change, the reload button) stops it — a stale answer or a stale
     retry must not repaint the row.
   - The pick survives the outage. The rebuild that follows a failure has no
     options to hold it, so the answer is kept aside and put back by the read
     that finally succeeds.

   Timers are fired by hand; the waits themselves are asserted from
   ROLES_RETRY_MS so this stays a harness, not a clock. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const markup = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");

let failures = 0;
function check(label, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) return;
  failures++;
  console.error(`FAIL ${label}\n  got  ${g}\n  want ${w}`);
}

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf(") {", start) + 2; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function block(marker) {
  const start = src.indexOf(marker);
  if (start < 0) throw new Error(`cannot locate ${marker} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${marker}`);
}

const RETRY = JSON.parse(
  src.match(/const ROLES_RETRY_MS = (\[[\s\S]*?\]);/)[1].replace(/,\s*\]/, "]")
);
const RELOAD_HANDLER = block('$("new-role-reload")?.addEventListener("click"') + ");";

/* ---- the row's markup -------------------------------------------------- */
check("the role row ships a reload button",
      /id="new-role-reload"/.test(markup), true);
check("and a line to say why the list is missing",
      /id="new-role-note"/.test(markup), true);
check("the button is inside the row that carries the picker",
      /class="new-role-row"[\s\S]*?<select name="role"><\/select>[\s\S]*?id="new-role-reload"/
        .test(markup), true);

/* ---- where the vocabulary is read for ---------------------------------- */
const bootSource = slice("boot");
check("the boot after a restart re-reads the list, with no mesh argument",
      /refreshRoles\(\),\n\s*refreshWorkspaces\(\),/.test(bootSource), true);
check("...as does the refresh-all button",
      /refreshHarnesses\(\),\n\s*refreshRoles\(\),\n\s*refreshProfiles\(\),/.test(src),
      true);
check("a mesh pick is still read for that mesh",
      /if \(form\.mesh\.value\) await (openingReads\(\(\) => )?refreshRoles\(form\.mesh\.value\)\)?;/.test(src),
      true);
check("no argument means the mesh the picker holds",
      /meshName = \(document\.querySelector\("#new-session select\[name=mesh\]"\) \|\| \{\}\)\.value \|\| ""/
        .test(src), true);

/* ---- the stub form ----------------------------------------------------- */
function makeSelect() {
  const s = {
    options: [],
    _value: "",
    appendChild(option) { this.options.push(option); },
    get value() { return this._value; },
    // A real select drops a value no option carries; the row leans on that.
    set value(v) {
      this._value = this.options.some((o) => o.value === v) ? v : "";
    },
  };
  Object.defineProperty(s, "innerHTML", {
    get() { return ""; },
    set(v) { if (!v) s.options.length = 0; },
  });
  return s;
}

function makeNode() {
  const classes = new Set(["hidden"]);
  return {
    textContent: "", title: "",
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, on) => { if (on === undefined ? !classes.has(c) : on) classes.add(c); else classes.delete(c); },
      contains: (c) => classes.has(c),
    },
  };
}

function makeSetting() {
  const select = makeSelect();
  const button = makeNode();
  button.handler = null;
  button.addEventListener = (type, fn) => { if (type === "click") button.handler = fn; };
  const nodes = {
    "role-stance": makeNode(),
    "new-role-note": makeNode(),
    "new-role-reload": button,
  };
  const form = { mesh: { value: "" }, role: select, contains: () => true };
  const document_ = {
    querySelector: (sel) =>
      sel === "#new-session select[name=role]" ? select : null,
  };
  const $ = (id) => (id === "new-session" ? form : nodes[id] || null);
  return { select, button, nodes, form, document: document_, $ };
}

/* Timers are captured rather than run: the harness decides when a retry
   fires, and asserts the wait it was scheduled with. */
function makeClock() {
  const queue = [];
  return {
    queue,
    setTimeout: (fn, ms) => { const t = { fn, ms, done: false }; queue.push(t); return t; },
    clearTimeout: (t) => { if (t) t.done = true; },
    live: () => queue.filter((t) => !t.done),
    async fire(index = 0) {
      const t = queue.filter((x) => !x.done)[index];
      if (!t) throw new Error("no pending retry to fire");
      t.done = true;
      t.fn();
      await settle();
    },
  };
}

async function settle() {
  // The retry's own promise chain is not awaited by the caller, so let the
  // microtasks drain before the row is read.
  for (let i = 0; i < 6; i++) await Promise.resolve();
}

function build(setting, clock, read) {
  const body = [
    "let rolesByName = {};",
    "let rolesDefault = '';",
    "let rolesRequest = 0;",
    `const ROLES_RETRY_MS = ${JSON.stringify(RETRY)};`,
    "let rolesRetryAt = 0;",
    "let rolesRetryTimer = null;",
    "let rolesPending = '';",
    // The form's own reset parks and clears picks the same way (see
    // restoreNewFormPristine); these are the four it already cleared.
    "let newFormPristine = null;",
    "let pendingNewMesh = '';",
    "let pendingWorktreeMode = '';",
    "let newWfPicked = false;",
    "let newSubroleTicks = new Set();",
    slice("refreshRoles"),
    slice("stopRoleRetry"),
    slice("readRoles"),
    slice("renderRoleReload"),
    slice("rememberRolePick"),
    slice("renderRoleStance"),
    slice("restoreNewFormPristine"),
    RELOAD_HANDLER,
  ].join("\n");
  const factory = new Function(
    "api", "document", "Option", "setTimeout", "clearTimeout", "$",
    "renderSubroles", "encodeURIComponent", "read",
    `${body}
     return {
       refreshRoles, readRoles, restoreNewFormPristine,
       // The page's pristine snapshot for one control: a spawn REQUEST puts
       // the form back on the page's own answers before it is drawn.
       setPristine: (control, value) => { newFormPristine = new Map([[control, value]]); },
       state: () => ({ retryAt: rolesRetryAt, pending: rolesPending,
                       byName: rolesByName, request: rolesRequest }),
     };`
  );
  return factory(
    (...args) => read(...args),
    setting.document,
    function Option(label, value) {
      return { label, value: value === undefined ? label : value };
    },
    clock.setTimeout, clock.clearTimeout, setting.$,
    () => {},
    encodeURIComponent,
    read
  );
}

function rolesResponse(...names) {
  return {
    ok: true,
    json: async () => ({
      default: "worker",
      roles: names.map((name) => ({ name, aliases: [], stance: `${name} stance` })),
    }),
  };
}

const DOWN = () => Promise.reject(new Error("network"));

/* ---- 1. a failed read is retried, and the pick comes back --------------- */
async function testRetryRestoresThePick() {
  const setting = makeSetting();
  const clock = makeClock();
  let calls = 0;
  let down = false;
  const read = () => {
    calls++;
    return down ? DOWN() : Promise.resolve(rolesResponse("worker", "leader"));
  };
  const row = build(setting, clock, read);

  await row.refreshRoles("claunch");
  check("a good read paints the vocabulary",
        setting.select.options.map((o) => o.value), ["", "worker", "leader"]);

  // The operator picks a role, then the mesh row moves and the read fails.
  setting.select.value = "leader";
  row.state();
  down = true;
  setting.form.mesh.value = "claunch";
  await row.refreshRoles("claunch");
  check("the failure says the daemon is not answering",
        setting.select.options.map((o) => o.value), [""]);
  check("...and says it in the row's own line",
        setting.nodes["new-role-note"].textContent,
        "the daemon is not answering — reading the role list again shortly");
  check("...and marks the reload button",
        setting.button.classList.contains("failing"), true);
  check("a retry is scheduled", clock.live().length, 1);
  check("with the first wait of the chain", clock.live()[0].ms, RETRY[0]);
  check("no option was left holding an old mesh's role", setting.select.value, "");

  // The daemon comes back.
  down = false;
  const before = calls;
  await clock.fire();
  check("the retry reads again", calls, before + 1);
  check("the list is back",
        setting.select.options.map((o) => o.value), ["", "worker", "leader"]);
  check("the pick the operator made is restored",
        setting.select.value, "leader");
  check("the row's line clears",
        setting.nodes["new-role-note"].classList.contains("hidden"), true);
  check("and the button stops warning",
        setting.button.classList.contains("failing"), false);
  check("the retry budget is given back", row.state().retryAt, 0);
}

/* ---- 2. the chain stops after the last wait ---------------------------- */
async function testChainGivesUp() {
  const setting = makeSetting();
  const clock = makeClock();
  let calls = 0;
  const row = build(setting, clock, () => { calls++; return DOWN(); });
  await row.refreshRoles("claunch");
  for (let i = 0; i < RETRY.length; i++) {
    check(`retry ${i + 1} waits ${RETRY[i]}ms`, clock.live()[0]?.ms, RETRY[i]);
    await clock.fire();
  }
  check("every wait was spent", calls, RETRY.length + 1);
  check("nothing more is scheduled", clock.live().length, 0);
  check("the row says how to get the list back",
        setting.select.options[0].label,
        "(no roles available — press reload to read them again)");
  check("...and the line names the same control",
        setting.nodes["new-role-note"].textContent,
        "the daemon did not answer — press reload to read the role list again");
}

/* ---- 3. the reload button reads now, without waiting ------------------- */
async function testReloadButton() {
  const setting = makeSetting();
  const clock = makeClock();
  let down = true;
  let calls = 0;
  const row = build(setting, clock, () => {
    calls++;
    return down ? DOWN() : Promise.resolve(rolesResponse("worker", "reviewer"));
  });
  await row.refreshRoles("claunch");
  check("a retry is pending before the press", clock.live().length, 1);
  down = false;
  setting.button.handler();
  await settle();
  check("the press read the list at once", calls, 2);
  check("the row is filled without waiting for the retry",
        setting.select.options.map((o) => o.value), ["", "worker", "reviewer"]);
  check("the pending retry is dropped", clock.live().length, 0);
}

/* ---- 4. a stale answer and a stale retry never repaint the row --------- */
async function testSupersededReadsAreDropped() {
  const setting = makeSetting();
  const clock = makeClock();
  let pending = [];
  const row = build(setting, clock, (url) => new Promise((resolve) => {
    pending.push({ url, resolve });
  }));
  row.refreshRoles("first");      // never answered yet
  row.refreshRoles("second");
  await settle();
  check("both reads are in flight",
        pending.map((p) => p.url),
        ["/api/mesh/first/roles", "/api/mesh/second/roles"]);
  pending[1].resolve(rolesResponse("worker"));
  await settle();
  check("the newer read paints the row",
        setting.select.options.map((o) => o.value), ["", "worker"]);
  pending[0].resolve(rolesResponse("leader", "reviewer"));
  await settle();
  check("the older answer is dropped",
        setting.select.options.map((o) => o.value), ["", "worker"]);
}

/* ---- 5. a spawn REQUEST does not inherit the parked pick -------------- */
/* The row parks its answer so a retry can put it back. A spawn REQUEST is the
   one opening that must NOT have it: restoreNewFormPristine puts every row
   the request does not name back on the page's own answer (claunch-130zs,
   gds6-k3r4.1), and a parked role would be written back by the read that
   follows the reset — the request's form would carry the browser's last role
   into a session nobody named it for. */
async function testSpawnRequestDoesNotInheritThePick() {
  const setting = makeSetting();
  const clock = makeClock();
  let down = false;
  const row = build(setting, clock, () => down ? DOWN()
    : Promise.resolve(rolesResponse("worker", "leader")));

  await row.refreshRoles("claunch");
  setting.select.value = "leader";
  await row.refreshRoles("claunch");
  check("a later read parks the row's pick", row.state().pending, "leader");

  // The daemon is mid-restart when the request opens the form.
  down = true;
  await row.refreshRoles("claunch");
  check("the failed read left a retry pending", clock.live().length, 1);

  // The request's opening: the form goes back to the page's own answers.
  row.setPristine(setting.select, "");
  row.restoreNewFormPristine();
  check("the reset drops the parked answer", row.state().pending, "");
  check("...and the retry chain with it", clock.live().length, 0);

  // The read the form makes on the way in fills the emptied row.
  down = false;
  await row.refreshRoles("");
  check("the request's row stays empty",
        setting.select.options.map((o) => o.value), ["", "worker", "leader"]);
  check("...on no role at all",
        setting.select.value, "");
  check("...and parks nothing either", row.state().pending, "");
}

(async () => {
  await testRetryRestoresThePick();
  await testChainGivesUp();
  await testReloadButton();
  await testSupersededReadsAreDropped();
  await testSpawnRequestDoesNotInheritThePick();
  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("role retry: ok");
})();
