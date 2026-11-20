/* The workspaces page's board-setup hint (claunch-9jgr2), run against the
   real wsRow / wsBoardNotice / refreshWorkspaces from app.js.

   The page used to register a directory and say nothing about its board; the
   board appeared later, silently, on the first `claunch beads` call — and on
   a machine where nobody passed --shared-server, that first appearance was an
   embedded board. Three things have to hold now:

   * a row whose directory exists and whose board does not carries the setup
     command, and the command is THE DAEMON'S (wsInitCommand, filled from
     /api/workspaces' init_command) — never a literal in this file, or the
     card and the CLI drift with nothing going red;
   * a row whose board is present says nothing about setting one up;
   * an older daemon that sends no init_command draws no hint rather than a
     guess.

   And the registration side: a board failure is reported on its own line, a
   timeout is drawn as "may still be running" rather than as a refusal (so the
   operator does not register the same directory twice), and a refusal keeps
   the daemon's own sentence. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("node:assert/strict");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.search(new RegExp(`(async )?function ${name}\\(`));
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function el(tag, cls, text) {
  return {
    tag, cls: cls || "", text: text === undefined ? "" : String(text),
    children: [], handlers: {}, title: "", type: "",
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(ev, fn) { (this.handlers[ev] = this.handlers[ev] || []).push(fn); },
  };
}

function flat(n, out = []) {
  out.push(n);
  for (const c of n.children || []) flat(c, out);
  return out;
}
const deepText = (n) => n.text + (n.children || []).map(deepText).join("");
const textOf = (n) => flat(n).map(deepText).join(" ");

let renders = 0;
let sent = [];
let nextReply = { ok: true, json: async () => ({ workspaces: [] }) };
const ctx = {
  el,
  wsOpen: true,
  wsSyncOpen: new Set(),
  wsSessionsIn: () => [],
  wsVscodeControls: () => el("span", "vscode"),
  wsSyncToggle: () => {},
  wsRemove: () => {},
  wsRefreshAllBadge: () => null,
  wsUsageButton: () => el("button", "ws-usage", "size"),
  wsGitSummary: {},
  wsTreesOpen: new Set(),
  // The git badges are another harness's subject (workspacebadges_check.js);
  // this one is about the board hint, so they answer empty.
  wsGitBadges: () => [],
  sessionsCache: [],
  renderWorkspaces: () => { renders++; },
  navigator: { clipboard: { writeText: (t) => { ctx.copied = t; } } },
  // `refreshWorkspaces` reads the create form's Directory row; the page under
  // test is the workspaces page, where that row does not exist.
  document: { querySelector: () => null },
  currentPage: "settings",
  composeSpawn: () => {},
  api: async (url, opts) => { sent.push({ url, opts }); return nextReply; },
};
vm.createContext(ctx);
vm.runInContext(
  "let wsInitCommand = '';\nlet wsError = '';\nlet wsNotice = '';\n" +
  "let wsDraft = { path: '', name: '' };\n" +
  "let workspacesCache = [];\n" +
  "let workspacesRendered = null;\n" +
  "let workspacesFormRendered = null;\n" +
  [slice("wsRow"), slice("wsBoardNotice"), slice("wsAdd"),
   slice("refreshWorkspaces"), slice("wsPathKey")].join("\n") +
  "\nthis.row = wsRow; this.notice = wsBoardNotice; this.add = wsAdd;" +
  "\nthis.refresh = refreshWorkspaces;" +
  "\nthis.state = () => ({ wsError, wsNotice, wsInitCommand, wsDraft });" +
  "\nthis.setError = (v) => { wsError = v; };" +
  "\nthis.setNotice = (v) => { wsNotice = v; };",
  ctx
);

(async () => {
  /* ---- 1. the hint: shown for a boardless row, from the daemon's text --- */
  // Deliberately NOT the string a hardcoded card would carry: a copy of the
  // real command in app.js would pass a test that only looks for that string.
  // The daemon's answer is the only thing that can produce this one.
  const COMMAND = "claunch beads init --workspace <name> --shared-server --json";
  nextReply = { ok: true, json: async () => ({
    workspaces: [{ name: "alpha", path: "/r/alpha", exists: true,
                   board_missing: true, board_mode: null }],
    init_command: COMMAND,
  }) };
  await ctx.refresh({ form: false });
  assert.equal(ctx.state().wsInitCommand, COMMAND,
    "the command did not come from the daemon's answer");

  let row = ctx.row({ name: "alpha", path: "/r/alpha", exists: true,
                      board_missing: true, board_mode: null });
  let text = textOf(row);
  assert.ok(text.includes(COMMAND),
    `the row does not carry the setup command; drew: ${text}`);
  // The copy button copies the daemon's text, not a local one.
  const copy = flat(row).find((n) => n.text === "copy");
  assert.ok(copy, "the command has no copy button");
  copy.handlers.click[0]();
  assert.equal(ctx.copied, COMMAND, "copy did not use the daemon's command");

  /* ---- 2. a board that is there draws no hint ------------------------- */
  row = ctx.row({ name: "alpha", path: "/r/alpha", exists: true,
                  board_missing: false, board_mode: "server" });
  assert.ok(!textOf(row).includes("no board yet"),
    "a workspace whose board exists still offers to set one up");

  /* ---- 3. a missing DIRECTORY draws no hint either (exists says it) ---- */
  row = ctx.row({ name: "alpha", path: "/r/gone", exists: false,
                  board_missing: true });
  assert.ok(!textOf(row).includes(COMMAND),
    "a missing directory offered a board command — the directory is the problem");

  /* ---- 4. an older daemon sends no command: no hint, no guess --------- */
  ctx.setNotice("");
  nextReply = { ok: true, json: async () => ({
    workspaces: [{ name: "alpha", path: "/r/alpha", exists: true,
                   board_missing: true }],
  }) };
  await ctx.refresh({ form: false });
  assert.equal(ctx.state().wsInitCommand, "");
  row = ctx.row({ name: "alpha", path: "/r/alpha", exists: true,
                  board_missing: true });
  assert.ok(!textOf(row).includes("claunch beads init"),
    "a command was drawn from an answer that carried none");

  /* ---- 5. the registration notices ------------------------------------ */
  // Board made.
  assert.match(
    ctx.notice({ workspace: { name: "alpha" },
                 board: { created: true, imported: false, policy: true,
                          gitignore: true }, board_error: null }),
    /registered and its board set up.*database created/);
  // Already there.
  assert.match(ctx.notice({ workspace: { name: "alpha" }, board: "present" }),
    /already there/);
  // The board half failed: the registration stands, and the sentence says so.
  const failed = ctx.notice({ workspace: { name: "alpha" }, board: null,
                              board_error: "'bd' is not installed" });
  assert.match(failed, /registered, but its board was not set up/);
  assert.match(failed, /not installed/, "the daemon's reason was dropped");
  assert.match(failed, /registration stands/);

  /* ---- 6. wsAdd: a timeout is not a refusal --------------------------- */
  // A timeout: the operator must be told the daemon may still be working.
  nextReply = { ok: true, json: async () => ({ workspaces: [] }) };
  const timeout = new Error("Request timed out after 30 seconds.");
  timeout.name = "TimeoutError";
  const realApi = ctx.api;
  ctx.api = async () => { throw timeout; };
  await ctx.add("/r/alpha", "alpha");
  let state = ctx.state();
  assert.match(state.wsError, /may still be/,
    `a timeout was drawn as a plain failure: ${state.wsError}`);
  assert.ok(state.wsDraft.path, "the typed path was thrown away on a timeout");
  ctx.api = realApi;

  // A refusal keeps the daemon's own sentence and is not softened.
  nextReply = { ok: false, status: 400,
                json: async () => ({ error: "no such directory: /r/nope" }) };
  await ctx.add("/r/nope", "nope");
  state = ctx.state();
  assert.equal(state.wsError, "no such directory: /r/nope");
  assert.ok(!/may still be/.test(state.wsError),
    "a refusal was drawn as a timeout");

  console.log("workspaceboardinit_check: ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
