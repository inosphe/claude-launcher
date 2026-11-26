/* The client → server board dump on the Workspaces page (claunch-6hhbz.3).

   Pins what the page decides before anything reaches the daemon:
   - 「모두 use client」 leaves a PROTECTED conflict (the server copy is
     in_progress under someone) unset, and never puts it in `force`;
   - picking use client on that row by itself is the one way into `force`;
   - 「모두 use server」 takes every conflict, protected ones included, and
     clears `force`;
   - the apply body carries the preview's revisions;
   - the block draws one row per conflict with the fields side by side, the
     protected warning on the protected row only, and both bulk buttons;
   - a board that is not declared remote gets no dump block.
   The functions are taken from app.js itself, so a renamed or reshaped
   function fails here rather than passing against a copy. */
const fs = require("fs");
const path = require("path");
const assert = require("assert");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(from, to) {
  const a = src.indexOf(from);
  const b = src.indexOf(to, a + 1);
  if (a < 0 || b < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return src.slice(a, b);
}

/* ---- stub DOM --------------------------------------------------------- */
function node(tag) {
  return {
    tag, cls: "", text: "", title: "", kids: [], handlers: {}, dataset: {},
    classList: { add() {} },
    appendChild(c) { this.kids.push(c); return c; },
    addEventListener(k, fn) { (this.handlers[k] ||= []).push(fn); },
    get className() { return this.cls; },
    set className(v) { this.cls = String(v); },
    get textContent() { return this.text; },
    set textContent(v) { this.text = String(v); },
  };
}
const document = {
  createElement: (tag) => node(tag),
  createTextNode: (t) => ({ tag: "#text", text: String(t), kids: [] }),
};
function walk(n, out = []) {
  out.push(n);
  for (const k of n.kids || []) walk(k, out);
  return out;
}
function byClass(root, cls) {
  return walk(root).filter((n) => (n.cls || "").split(/\s+/).includes(cls));
}
function textOf(n) {
  return walk(n).map((x) => x.text || "").join(" ");
}

let rendered = 0;
function renderWorkspaces() { rendered += 1; }
const window = { confirm: () => true };
async function api() { throw new Error("no network in this harness"); }

const code = [
  slice("function el(tag, cls, text) {", "/* ---------------------------"),
  slice("const boardDumpState = {};", "async function beadsBoardWrite(board, run)"),
].join("\n");
eval(code + "\nglobalThis.__bd = { boardDumpEligible, boardDumpOf, " +
     "boardDumpBulk, boardDumpPick, boardDumpBody, boardDumpBlock };");
const D = globalThis.__bd;

const row = { board: "sz", transport: "remote", host: "wsl-host", root: "/ws/sz" };
const st = D.boardDumpOf("sz");
st.phase = "preview";
st.preview = {
  counts: { missing: 1, same: 1, conflict: 2, excluded: 0 },
  comments_supported: true,
  items: [
    { id: "sz-new", kind: "missing", title: "n", client: { status: "open" } },
    { id: "sz-same", kind: "same", title: "s", comments_to_add: ["x"], edges_to_add: [] },
    { id: "sz-diff", kind: "conflict", title: "d", revision: "7", protected: false,
      diff: [{ field: "title", client: "client title", server: "server title" }],
      server: { assignee: "" } },
    { id: "sz-wip", kind: "conflict", title: "w", revision: "9", protected: true,
      diff: [{ field: "assignee", client: "s3", server: "s99" }],
      server: { assignee: "s99" } },
  ],
};

/* bulk use client skips the protected row */
D.boardDumpBulk(st, "client");
assert.deepStrictEqual(st.choices, { "sz-diff": "client" });
assert.deepStrictEqual(D.boardDumpBody(st).force, []);

/* the protected row picked by itself is the way into force */
D.boardDumpPick(st, st.preview.items[3], "client");
let body = D.boardDumpBody(st);
assert.deepStrictEqual(body.choices, { "sz-diff": "client", "sz-wip": "client" });
assert.deepStrictEqual(body.force, ["sz-wip"]);
assert.deepStrictEqual(body.revisions, { "sz-diff": "7", "sz-wip": "9" });

/* a second bulk use client does not undo the individual pick */
D.boardDumpBulk(st, "client");
assert.deepStrictEqual(D.boardDumpBody(st).force, ["sz-wip"]);

/* bulk use server takes everything and clears force */
D.boardDumpBulk(st, "server");
body = D.boardDumpBody(st);
assert.deepStrictEqual(body.choices, { "sz-diff": "server", "sz-wip": "server" });
assert.deepStrictEqual(body.force, []);

/* drawing */
const block = D.boardDumpBlock(row);
const conflicts = byClass(block, "board-dump-conflict");
assert.strictEqual(conflicts.length, 2, "one row per conflict");
const warns = byClass(block, "board-dump-protected");
assert.strictEqual(warns.length, 1, "the protected warning is on one row");
assert.ok(textOf(warns[0]).includes("s99"), "the warning names the assignee");
assert.strictEqual(conflicts[1].dataset.issue, "sz-wip");
assert.ok(byClass(conflicts[1], "board-dump-protected").length === 1);
assert.ok(byClass(conflicts[0], "board-dump-protected").length === 0);
const diffRow = byClass(conflicts[0], "board-dump-diff-row")[0];
assert.ok(textOf(diffRow).includes("client title") &&
          textOf(diffRow).includes("server title"), "fields side by side");
assert.strictEqual(textOf(byClass(block, "board-dump-all-client")[0]).trim(),
                   "모두 use client");
assert.strictEqual(textOf(byClass(block, "board-dump-all-server")[0]).trim(),
                   "모두 use server");
assert.strictEqual(byClass(block, "board-dump-apply").length, 1);

/* the bulk button really does what the function does */
byClass(block, "board-dump-all-client")[0].handlers.click[0]();
assert.deepStrictEqual(st.choices, { "sz-diff": "client", "sz-wip": "server" });

/* a local board gets no block */
assert.strictEqual(D.boardDumpEligible({ board: "x", transport: "local", root: "/x" }), false);
assert.strictEqual(D.boardDumpEligible({ board: "x", transport: "remote", host: "h",
                                         root: "", unresolved: true }), false);
assert.strictEqual(D.boardDumpEligible(row), true);

console.log("boarddump_check: ok");
