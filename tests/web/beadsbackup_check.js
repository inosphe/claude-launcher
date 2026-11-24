/* Settings ▸ Beads ▸ Board backup, run against the real functions from app.js.

   The card's job is to make three states that all look like "no backup yet"
   distinguishable, because they call for different actions:

     - OFF          — the default; nothing is run, and that is not a fault;
     - never due    — nothing to send, no schedule to keep; nothing is wrong;
     - failed       — a person has to look at the remote.

   What this measures:
     1. the off answer draws the off sentence and NO board rows and NO button
        (pressing "Back up now" on a worker that is not running is refused by
        the route, so offering it is a trap);
     2. a failed board prints the daemon's error AND its own why sentence --
        a row that only says "never backed up" hides the failure;
     3. the button POSTs to the manual route exactly once, and says on the
        card that the outcome arrives later (measured: the push forks bd);
     4. the never-pushed-and-never-written board's row carries the sentence
        that keeps it from reading as a defect.
*/
// Settings renderers call tx(); load the catalog with English chosen (claunch-2ybw3.13).
require("./i18n_en.cjs");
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
  let start = src.indexOf(`async function ${name}(`);
  if (start < 0) start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

/* A DOM just rich enough for these builders. */
function el(tag, cls, text) {
  return {
    tag, cls: cls || "", text: text === undefined ? "" : String(text),
    children: [], handlers: {}, attrs: {}, title: "", disabled: false,
    type: "",
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(ev, fn) {
      (this.handlers[ev] = this.handlers[ev] || []).push(fn);
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    querySelectorAll() { return []; },
  };
}
function all(node, out) {
  out = out || [];
  for (const c of node.children || []) { out.push(c); all(c, out); }
  return out;
}
const textOf = (n) => [n.text, ...(n.children || []).map(textOf)]
  .join(" ").replace(/\s+/g, " ").trim();

const sent = [];
const ctx = {
  el,
  document: {
    activeElement: null,
    createTextNode: (t) => ({ tag: "#text", text: String(t), children: [] }),
  },
  CSS: { escape: (s) => String(s) },
  // The answer rides /api/beads/connection (`beadsConn.backup`), not a
  // second route: the tab draws one answer per screen.
  beadsConn: null,
  beadsBackupBusy: false,
  beadsBackupError: "",
  renderWorkspaces: () => {},
  refreshBeadsConnection: async () => {},
  api: async (url, opts) => {
    sent.push({ url, opts });
    return { ok: true, status: 200, json: async () => ({ requested: true }) };
  },
  globalThis: {},
};
vm.createContext(Object.assign(ctx, { tx: globalThis.tx }));
vm.runInContext(
  ["beadsBackupCard", "beadsBackupRow", "beadsBackupNow"]
    .map(slice).join("\n"),
  ctx);
const withBackup = (backup) => { ctx.beadsConn = { backup }; };

/* ---- 1. off: the sentence, no rows, no button -------------------------- */
withBackup({
  enabled: false,
  why: "the backup worker is not running (daemon.backup_enabled)",
  boards: [],
});
const off = ctx.beadsBackupCard();
const offText = textOf(off);
assert.ok(/off — no board is backed up/.test(offText),
  `the off state did not say so: ${offText}`);
assert.ok(/daemon\.backup_enabled/.test(offText),
  "the off state does not say the key that turns it on");
assert.equal(all(off).filter((n) => n.tag === "button").length, 0,
  "the off card offers a button the route would refuse");
assert.equal(all(off).filter((n) => n.cls === "beads-backup-line").length, 0,
  "the off card drew board rows");

/* ---- 2. a failed board shows the error AND the why -------------------- */
withBackup({
  enabled: true, last_sweep: 1_700_000_000, boards: [{
    board: "claunch", last_push: null, last_write: 1_699_000_000,
    last_error: "push failed (1): rejected", last_message: "",
    due: false, why: "the last push failed; it is retried on the next quiet window",
  }],
});
const failed = ctx.beadsBackupCard();
const failedText = textOf(failed);
assert.ok(/claunch/.test(failedText), "the row lost the board name");
assert.ok(/never backed up/.test(failedText),
  "a board with no successful push must say so");
assert.ok(/push failed \(1\): rejected/.test(failedText),
  `the failure is not on the card: ${failedText}`);
assert.ok(/retried on the next quiet window/.test(failedText),
  `the daemon's why sentence is missing: ${failedText}`);

/* ---- 3. never pushed, never written: the sentence that is not a defect - */
withBackup({
  enabled: true, last_sweep: null, boards: [{
    board: "gds6", last_push: null, last_write: null, last_error: "",
    last_message: "", due: false,
    why: "never pushed and no writes seen — nothing to send until this board is written to",
  }],
});
const idle = textOf(ctx.beadsBackupCard());
assert.ok(/never backed up/.test(idle));
assert.ok(/nothing to send until this board is written to/.test(idle),
  `the idle board reads as a defect: ${idle}`);
assert.ok(!/failed/.test(idle),
  `an idle board is not a failed one: ${idle}`);

/* ---- 4. the button asks the manual route once, and says so ------------ */
withBackup({
  enabled: true, last_sweep: null,
  boards: [{ board: "gds6", last_push: null,
             last_write: null, last_error: "", due: false, why: "x" }],
});
const card = ctx.beadsBackupCard();
const buttons = all(card).filter((n) => n.tag === "button");
assert.equal(buttons.length, 1, `the card drew ${buttons.length} buttons`);
assert.equal(buttons[0].text, "Back up now");
assert.ok(/answers immediately/.test(textOf(card)),
  "the card does not say the request answers before the push finishes");
assert.ok(/next refresh/.test(textOf(card)),
  "the card does not say the outcome arrives on a refresh");

(async () => {
  await buttons[0].handlers.click[0]();
  assert.equal(sent.length, 1, "the button issued no request");
  assert.equal(sent[0].url, "/api/beads/backup/now",
    `the button posted to ${sent[0].url}`);
  assert.equal(sent[0].opts.method, "POST");
  assert.equal(ctx.beadsBackupBusy, false,
    "the busy flag was left set after a successful request");

  /* A refusal is shown, not swallowed. */
  ctx.api = async () => ({
    ok: false, status: 409,
    json: async () => ({ requested: false,
                         why: "the backup worker is not running" }),
  });
  await ctx.beadsBackupNow();
  assert.ok(/the backup worker is not running/.test(ctx.beadsBackupError),
    `a 409 was not shown: ${ctx.beadsBackupError}`);
  assert.equal(ctx.beadsBackupBusy, false,
    "the busy flag was left set after a refusal");

  console.log("beadsbackup_check: ok");
})();
