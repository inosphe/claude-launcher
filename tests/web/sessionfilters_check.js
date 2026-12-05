/* The rail's state filter: current working records, running sessions, killed
   records, paused records and archived records. Exercise the shipped helper
   and DOM state so a label can never claim one partition while the rows show
   another. */
const fs = require("fs");
const path = require("path");

const root = path.join(__dirname, "..", "..");
const src = fs.readFileSync(path.join(
  root, "src", "claude_launcher", "web", "static", "app.js"), "utf8");
const html = fs.readFileSync(path.join(
  root, "src", "claude_launcher", "web", "static", "index.html"), "utf8");
const css = fs.readFileSync(path.join(
  root, "src", "claude_launcher", "web", "static", "style.css"), "utf8");

const a = src.indexOf("const SESSION_FILTER_KEY");
const b = src.indexOf("async function refreshSessions(", a);
if (a < 0 || b <= a) throw new Error("cannot locate session-filter helper");

function classes(initial = []) {
  const values = new Set(initial);
  return {
    values,
    api: { toggle(name, on) { if (on) values.add(name); else values.delete(name); } },
  };
}

const sessions = [
  { name: "run", status: "busy" },
  { name: "dead", status: "exited" },
  { name: "held", status: "exited", paused_at: "2026-09-02T00:00:00Z" },
  { name: "old", status: "exited", archived_at: "2026-08-28T00:00:00Z" },
  { name: "asleep", status: "exited", held_at: "2026-10-09T00:00:00Z" },
  // In the boot's restore queue (claunch-0j6gb.2): a hold the queue owns.
  { name: "queued", status: "exited", held_at: "2026-10-13T00:00:00Z", delayed_at: "2026-10-13T00:00:00Z" },
  // Ended by itself with an error (claunch-0j6gb.1).
  { name: "crashed", status: "exited", exit_code: 1, failed_at: "2026-10-13T00:00:00Z" },
];
const rows = sessions.map((session) => {
  const state = classes();
  return { dataset: { name: session.name }, classList: state.api, classes: state.values };
});
const list = { querySelectorAll: (selector) => selector === "li[data-name]" ? rows : [] };
const buttons = {};
for (const filter of ["current", "running-paused", "running", "hold", "delayed", "failed", "killed", "paused", "archived"]) {
  buttons[filter] = {
    textContent: "", children: [], attrs: {},
    append(...children) { this.children.push(...children); },
    setAttribute(name, value) { this.attrs[name] = value; },
  };
}
const writes = [];
const localStorage = {
  getItem: () => "killed",
  setItem: (key, value) => writes.push([key, value]),
};
const document = {
  createTextNode: (text) => ({ textContent: text }),
  createElement: () => ({}),
};
const refreshes = [];
const ctx = {};
new Function("exports", "BASE", "localStorage", "sessionsCache", "$", "document",
  "sessMeshes", "refreshSessions",
  src.slice(a, b) +
  "\nexports.restore = restoreSessionFilter;" +
  "\nexports.category = sessionCategory;" +
  "\nexports.matches = sessionMatchesFilter;" +
  "\nexports.counts = sessionFilterCounts;" +
  "\nexports.sync = syncSessionFilters;" +
  "\nexports.set = setSessionFilter;" +
  "\nexports.setGroup = setSessionGroup;" +
  "\nexports.groupRows = sessionGroupRows;" +
  "\nexports.workspace = sessionWorkspaceGroup;" +
  "\nexports.current = () => sessionFilter;")(
    ctx, "/t/local/", localStorage, sessions,
    (id) => id === "session-list" ? list : buttons[id.replace("session-filter-", "")],
    document,
    (name) => name === "alpha" ? [{ mesh: "mesh-a" }] :
      name === "beta" ? [{ mesh: "mesh-b" }] : [],
    (options) => refreshes.push(options?.state)
  );

let failures = 0;
function check(what, got, want) {
  if (JSON.stringify(got) !== JSON.stringify(want)) {
    console.error(`FAIL ${what}\n  got  ${JSON.stringify(got)}` +
                  `\n  want ${JSON.stringify(want)}`);
    failures++;
  }
}

check("the seven lifecycle categories are disjoint",
      sessions.map(ctx.category), ["running", "killed", "paused", "archived", "hold", "delayed", "failed"]);
check("current combines running, killed, paused, hold, delayed and failed",
      sessions.map((s) => ctx.matches(s, "current")), [true, true, true, false, true, true, true]);
check("running-paused includes hold and delayed, not failed",
      sessions.map((s) => ctx.matches(s, "running-paused")), [true, false, true, false, true, true, false]);
check("hold alone shows only the held record",
      sessions.map((s) => ctx.matches(s, ["hold"])), [false, false, false, false, true, false, false]);
check("delayed alone shows only the queued record",
      sessions.map((s) => ctx.matches(s, ["delayed"])), [false, false, false, false, false, true, false]);
check("failed alone shows only the failed record",
      sessions.map((s) => ctx.matches(s, ["failed"])), [false, false, false, false, false, false, true]);
check("every count describes its exact partition", ctx.counts(sessions),
      { current: 6, "running-paused": 4, running: 1, hold: 1, delayed: 1, failed: 1, killed: 1, paused: 1, archived: 1 });

ctx.sync(sessions);
check("the remembered killed filter is selected",
      Object.values(buttons).map((b) => b.attrs["aria-pressed"]),
      ["false", "false", "false", "false", "false", "false", "true", "false", "false"]);
check("killed shows only killed rows — a paused, held, delayed or failed record is not one",
      rows.map((row) => row.classes.has("session-filtered")), [true, false, true, true, true, true, true]);
check("counts are rendered beside every label",
      Object.values(buttons).map((b) => b.children[1].textContent),
      ["6", "4", "1", "1", "1", "1", "1", "1", "1"]);

check("legacy combined selection migrates", ctx.restore("running-paused"), ["running", "hold", "delayed", "paused"]);
check("legacy current migrates", ctx.restore("current"), ["running", "hold", "delayed", "failed", "killed", "paused"]);
check("a current preset saved before hold existed gains hold, delayed and failed",
      ctx.restore('["running","killed","paused"]'), ["running", "hold", "delayed", "failed", "killed", "paused"]);
check("a current preset saved before delayed and failed existed gains both",
      ctx.restore('["running","hold","killed","paused"]'), ["running", "hold", "delayed", "failed", "killed", "paused"]);
check("a running-paused preset saved before hold existed gains hold and delayed",
      ctx.restore('["running","paused"]'), ["running", "hold", "delayed", "paused"]);
check("nothing saved starts on running + paused", ctx.restore(null), ["running", "hold", "delayed", "paused"]);
check("invalid storage resets", ctx.restore('{bad'), ["running", "hold", "delayed", "paused"]);
check("invalid state resets", ctx.restore('["unknown"]'), ["running", "hold", "delayed", "paused"]);
check("empty selection survives reload", ctx.restore('[]'), []);
check("saved combination survives reload", ctx.restore('["running","archived"]'), ["running", "archived"]);

ctx.set("running");
check("running adds to killed", sessions.map((s) => ctx.matches(s)), [true, true, false, false, false, false, false]);
ctx.set("killed");
ctx.set("paused");
check("running and paused can both be pressed", sessions.map((s) => ctx.matches(s)), [true, false, true, false, false, false, false]);
check("independent buttons reflect the combination — without hold it is not the preset",
      Object.values(buttons).map((b) => b.attrs["aria-pressed"]),
      ["false", "false", "true", "false", "false", "false", "false", "true", "false"]);
check("combination is remembered", writes.at(-1), ["claunch_session_filter:/t/local/", '["running","paused"]']);
ctx.set("running");
check("paused alone refreshes its partition", refreshes.at(-1), "paused");
ctx.set("archived");
check("archive adds to paused", sessions.map((s) => ctx.matches(s)), [false, false, true, true, false, false, false]);
check("mixed archive refreshes all selected categories", refreshes.at(-1), "all");
ctx.set("paused");
check("archive alone refreshes archived", refreshes.at(-1), "archived");
ctx.set("archived");
check("all buttons can be released", sessions.map((s) => ctx.matches(s)), [false, false, false, false, false, false, false]);
check("empty selection is saved", writes.at(-1)[1], "[]");
ctx.set("current");
check("current restores the working fleet", rows.map((row) => row.classes.has("session-filtered")), [false, false, false, true, false, false, false]);
check("current presses its six component buttons", Object.values(buttons).map((b) => b.attrs["aria-pressed"]),
      ["true", "false", "true", "true", "true", "true", "true", "true", "false"]);
ctx.set("current");
check("current is an idempotent preset", ctx.current(), ["running", "hold", "delayed", "failed", "killed", "paused"]);
ctx.set("archived");
check("adding archived releases current indicator", buttons.current.attrs["aria-pressed"], "false");
ctx.set("current");
check("current releases archived", buttons.archived.attrs["aria-pressed"], "false");
ctx.set("running-paused");
check("combined preset selects running, hold, delayed and paused", ctx.current(), ["running", "hold", "delayed", "paused"]);
check("combined preset count includes all four categories", buttons["running-paused"].attrs["aria-label"], "Running || Paused (4)");
check("combined preset has tooltip", buttons["running-paused"].attrs.title, "Running || Paused");
ctx.set("running-paused");
check("combined preset is idempotent", ctx.current(), ["running", "hold", "delayed", "paused"]);
ctx.set("killed");
check("adding killed releases combined preset", buttons["running-paused"].attrs["aria-pressed"], "false");
ctx.set("archived");
ctx.set("running-paused");
check("preset clears killed, failed and archived", sessions.map((s) => ctx.matches(s)), [true, false, true, false, true, true, false]);
check("preset stores only actual categories", writes.at(-1)[1], '["running","hold","delayed","paused"]');
check("combined preset is second in the page", [...html.matchAll(/id="session-filter-([^"]+)"/g)].map((m) => m[1]),
      ["current", "running-paused", "running", "hold", "delayed", "failed", "paused", "killed", "archived"]);
ctx.set("current");
// Above a phone the row wraps so no chip is cut off; at <= 600px it stays one
// line that scrolls sideways (claunch-w7jl5).
const baseRow = css.match(/^\.session-filter-buttons\s*\{[^}]*\}/m);
check("buttons wrap above a phone", !!baseRow && /flex-wrap:\s*wrap/.test(baseRow[0]) && !/overflow-x/.test(baseRow[0]), true);
const phoneBlock = css.match(/@media \(max-width: 600px\) \{[\s\S]*?\n\}\n/g) || [];
check("buttons stay in a scrolling single row on a phone", phoneBlock.some((b) => /^\s+\.session-filter-buttons\s*\{[^}]*flex-wrap:\s*nowrap;[^}]*overflow-x:\s*auto/m.test(b)), true);

const grouped = ctx.groupRows([
  [{ name: "alpha", cwd: "F:/works/repo/.claude/worktrees/a" }, 0],
  [{ name: "beta", cwd: "F:/works/repo/.claude/worktrees/b" }, 0],
  [{ name: "solo", cwd: "F:/other" }, 0],
], ["mesh", "workspace"]);
check("workspace collapses worktrees of one repository",
      [ctx.workspace({ cwd: "F:/works/repo/.claude/worktrees/a" }),
       ctx.workspace({ cwd: "F:/works/repo/.claude/worktrees/b" })],
      ["F:/works/repo", "F:/works/repo"]);
check("first selected group is the outer nesting level",
      grouped.filter((row) => row.type === "group").map((row) =>
        `${row.level}:${row.group}:${row.value}`),
      ["0:mesh:(no mesh)", "1:workspace:F:/other", "0:mesh:mesh-a",
       "1:workspace:F:/works/repo", "0:mesh:mesh-b", "1:workspace:F:/works/repo"]);
ctx.setGroup("workspace", true);
ctx.setGroup("mesh", true);
check("one grouping at a time: picking mesh replaces workspace",
      writes.slice(-2), [
        ["claunch_session_group_order:/t/local/", "[\"mesh\"]"],
        ["claunch_session_group:/t/local/", "true"],
      ]);
ctx.setGroup("mesh", false);
check("turning the grouping off leaves none",
      writes.slice(-2), [
        ["claunch_session_group_order:/t/local/", "[]"],
        ["claunch_session_group:/t/local/", "false"],
      ]);

check("the shipped page contains all nine state controls",
      ["current", "running-paused", "running", "hold", "delayed", "failed", "killed", "paused", "archived"].every((name) =>
        html.includes(`id="session-filter-${name}"`)), true);
check("every icon button has a tooltip and accessible name before polling",
      ["current", "running", "hold", "delayed", "failed", "paused", "killed", "archived"].every((name) => {
        const tag = html.match(new RegExp(`id="session-filter-${name}"[^>]*>`))?.[0] || "";
        return tag.includes(`title="${name[0].toUpperCase() + name.slice(1)}`)
          && tag.includes('aria-label="')
          && html.includes(`class="session-filter-icon filter-icon-${name}" aria-hidden="true"`);
      }), true);
check("poll preserves icon labels and tooltips", buttons.running.attrs["title"], "Running");
check("poll gives accessible name and count", buttons.running.attrs["aria-label"], "Running (1)");
check("poll renders an icon instead of visible label", buttons.running.children[0].className,
      "session-filter-icon filter-icon-running");
// And the poll refreshes the counts whenever the fleet changed, not only when
// the rail's rows are rebuilt: a daemon reset relaunches the same records, so
// the row signature can be unchanged while the counts must still be redrawn,
// and a rail press must not hold that redraw back the way it holds a rebuild.
check("counts follow the fleet on change, not only on a rail rebuild",
      src.includes("if (changed && typeof syncSessionFilters === \"function\")"),
      true);
// The recurring poll carries every unarchived record: the "current" view is
// running plus killed plus paused, and the bar counts all three. An
// active-only poll left killed/paused at 0 until their button was pressed
// and dropped a session from the rail the moment it exited.
check("the recurring poll asks for every unarchived record",
      src.includes('const state = (options && options.state) || "current";'),
      true);
check("no rail poll asks for the running records alone",
      !/refreshSessions\(\{\s*state:\s*"active"/.test(src) &&
      !src.includes('"current" ? "current" : "active"'), true);
check("archived sessions have a dedicated one-shot refresh control",
      html.includes('id="refresh-archived"') &&
      src.includes('refreshSessions({ state: "archived" })'), true);
check("filtered rows leave the layout",
      /#session-list\s*>\s*li\.session-filtered\s*\{[^}]*display:\s*none/.test(css), true);
check("the shipped page picks the grouping with one radio set: off, mesh, workspace",
      ["", "mesh", "workspace"].every((value) =>
        new RegExp(`type="radio" name="session-group-mode" value="${value}"`).test(html)) &&
      !html.includes('type="checkbox">\n        <span>Group by'), true);
check("the shipped page has the tab strip the groups are drawn into",
      html.includes('id="session-group-tabs"') && html.includes('role="tablist"'), true);
check("mesh grouping persists and rebuilds the rail",
      src.includes("const SESSION_GROUP_KEY") &&
      src.includes("const SESSION_GROUP_ORDER_KEY") &&
      src.includes("sessionGroupByMesh") &&
      src.includes("sessionGroupByWorkspace") &&
      src.includes("sessionGroupRows") &&
      src.includes("session-group-heading") &&
      src.includes("setSessionGroupByMesh"), true);
check("mesh group headings have dedicated styling",
      /\.session-group-toggle\s*\{/.test(css) &&
      /#session-list \.session-group-heading\s*\{/.test(css), true);

/* killSession, not killCurrentSession: the button's handler is now a
   one-line wrapper naming the attached session, and the body these
   checks are about -- the request, and what it does to the rail
   afterwards -- lives in the function it calls. Slicing from the
   wrapper still found a body, still passed, and inspected the wrong
   one. */
const killStart = src.indexOf("async function killSession(");
const killEnd = src.indexOf("async function archiveSession(", killStart);
const archiveStart = killEnd;
const archiveEnd = src.indexOf('$("term-archive")', archiveStart);
const bulkKillStart = src.indexOf('$("stop-all").addEventListener');
const bulkKillEnd = src.indexOf('$("resume-all").addEventListener', bulkKillStart);
const bulkArchiveStart = src.indexOf('$("archive-exited").addEventListener');
const bulkArchiveEnd = src.indexOf("for (const filter of SESSION_FILTERS)",
                                   bulkArchiveStart);
const actionBodies = {
  kill: src.slice(killStart, killEnd),
  archive: src.slice(archiveStart, archiveEnd),
  "bulk kill": src.slice(bulkKillStart, bulkKillEnd),
  "bulk archive": src.slice(bulkArchiveStart, bulkArchiveEnd),
};
// The button runs the shared header verb (claunch-1ltfz.1), and that verb is
// the inspected killSession on the attached session.
check("the terminal kill button invokes the inspected kill handler",
      /\$\("term-kill"\)\.addEventListener\("click",\s*\(\) => runHeaderVerb\("term-kill", currentName\)\)/.test(src)
        && /"term-kill": \(name\) => killSession\(name\)/.test(src),
      true);
for (const [action, body] of Object.entries(actionBodies)) {
  check(`${action} preserves the selected session filter`,
        !body.includes("setSessionFilter(") &&
        !body.includes("sessionFilter ="), true);
  check(`${action} preserves the current route and terminal`,
        !body.includes("location.hash") &&
        !body.includes("currentName = null") &&
        !body.includes("detach()") &&
        !body.includes("go("), true);
}

if (failures) process.exit(1);
console.log("sessionfilters_check: ok");
