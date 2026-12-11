/* The seven-way lifecycle partition, in the four browser copies
   (claunch-fa83c.3).

   `session_category` (daemon/session.py) files every record into one of
   seven words: archived, delayed, hold, failed, paused, killed, running. The
   web client re-derives the same partition from the same six fields in four
   files, because each page loads without app.js: `sessionCategory` in
   app.js, `sessionCategory` in megathread-page.js, `category` in
   hive-page.js and `category` in chart-page.js. The session docstring names
   the copies and calls the last one drifted -- it answered five words, so a
   session waiting in the restore queue was charted as a plain hold and one
   that died on its own as killed. Nothing failed, because no check compared
   them.

   Here they are compared: the same case table is run through each copy, and
   the table's expected answers are session_category's own. A copy that
   stops answering a case fails here instead of shipping a page whose words
   disagree with the rail's. */
const fs = require("fs");
const path = require("path");

const root = path.join(__dirname, "..", "..");
const files = {
  "app.js": ["sessionCategory", "sessionCategory"],
  "megathread-page.js": ["sessionCategory", "sessionCategory"],
  "hive-page.js": ["category", "hive"],
  "chart-page.js": ["category", "chart"],
};

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function slice(src, name, where) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in ${where}`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* session_category's own answers, read off the table it is tested with
   (tests/test_session_hold.py and daemon/session.py's branch order). */
const CASES = [
  ["running", {}, "running"],
  ["exited, no marker", { status: "exited" }, "killed"],
  ["paused", { status: "exited", paused_at: "t" }, "paused"],
  ["held", { status: "exited", held_at: "t" }, "hold"],
  ["held and paused", { status: "exited", held_at: "t", paused_at: "t" }, "hold"],
  ["delayed", { status: "exited", held_at: "t", delayed_at: "t" }, "delayed"],
  ["failed", { status: "exited", failed_at: "t" }, "failed"],
  ["archived", { status: "exited", archived_at: "t" }, "archived"],
  ["archived wins over a header", { status: "exited", held_at: "t", archived_at: "t" },
   "archived"],
  ["idle", { status: "idle" }, "running"],
  ["starting", { status: "starting" }, "running"],
];

for (const [file, [fn, where]] of Object.entries(files)) {
  const src = fs.readFileSync(path.join(root, "src", "claude_launcher", "web", "static", file),
                              "utf8");
  const body = slice(src, fn, file);
  const call = new Function("s", `${body}\nreturn ${fn}(s);`);
  for (const [label, record, want] of CASES) {
    const got = call({ ...record });
    check(`${where}: ${label}`, got === want, { got, want });
  }
}

if (failures) {
  console.log(`${failures} category-copy check(s) failed`);
  process.exit(1);
}
console.log("all category-copy checks passed");
