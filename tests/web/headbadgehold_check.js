/* The header badge tells a pinned hold from an ordinary one
   (claunch-aojyf).

   A pinned hold (claunch-oq0a8) is the one hold no automatic wake ends: a mesh
   message, a thread delivery, a notice and the restore queue are all refused
   at `SessionManager.queue_message`, and only a person's wake or respawn ends
   it. The rail row has drawn `hold (pinned)` for it since claunch-w8pwm; the
   session header drew only `hold`, so the bar a person reads while asking "why
   did nothing arrive" could not answer.

   The head is the same `paintHeaderState` for the session screen and a canvas
   tile's copy, so one slice of it settles both. The badge text, the class that
   colours it, and its title are what the check holds -- the check reads the
   shipped app.js, not a copy. */
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);
const css = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "style.css"),
  "utf8"
);

const a = src.indexOf("function paintHeaderState(");
const b = src.indexOf("/* The viewer's controls on a tile's copy of the header", a);
if (a < 0 || b <= a) throw new Error("cannot locate paintHeaderState");
const code = src.slice(a, b);

function badge() {
  return { textContent: "", className: "", title: "", status: "" };
}

function paint(record) {
  const el = badge();
  const find = (id) => (id === "term-status" ? el : null);
  const status = "exited";
  new Function(
    "badge", "sessionsCache", "status", "find",
    `function dotTitle() { return "dot grade"; }
     // paintHeaderState's other calls are other checks' business; a no-op keeps
     // this slice about the badge.
     function syncTermLife() {}
     function paintPinChip() {}
     function paintKillButton() {}
     function paintHeaderViewer() { return false; }
     ${code}
     paintHeaderState("s1", status, find, "session", null);`
  )(el, [{ name: "s1", status, ...record }], status, find);
  return el;
}

let failures = 0;
function check(name, actual, expected) {
  if (JSON.stringify(actual) === JSON.stringify(expected)) return;
  failures += 1;
  console.log(`FAIL ${name}: ${JSON.stringify(actual)} != ${JSON.stringify(expected)}`);
}

// An ordinary hold keeps the word it always had, and no pinned class.
const held = paint({ held_at: "2026-12-12T00:00:00Z" });
check("a plain hold still reads `hold`", held.textContent, "hold");
check("a plain hold takes the hold class and nothing else",
      held.className, "badge exited hold");
check("a plain hold keeps the dot's grade in its title",
      held.title, "dot grade");

// A pinned hold says the rail's words and takes the person's-decision class.
const pinned = paint({ held_at: "2026-12-12T00:00:00Z",
                       hold_pinned_at: "2026-12-12T00:00:00Z" });
check("a pinned hold says `hold (pinned)`", pinned.textContent, "hold (pinned)");
check("a pinned hold carries both classes",
      pinned.className, "badge exited hold pinned");
check("a pinned hold's title says what does not reach it",
      /nothing wakes this session but a person's wake or respawn/.test(pinned.title),
      true);

// A delayed record outranks both: it is the boot's restore queue and opens by
// itself, so the pin (or its absence) does not describe it.
const delayed = paint({ held_at: "2026-12-12T00:00:00Z",
                        hold_pinned_at: "2026-12-12T00:00:00Z",
                        delayed_at: "2026-12-12T00:00:00Z" });
check("delayed still wins over pinned", delayed.textContent, "delayed");
check("delayed takes no pinned class", delayed.className.includes("pinned"), false);

// A record that is not held at all is untouched by the new branch. (The head
// says plain `failed`; the exit code is the rail row's, not the badge's.)
const failed = paint({ failed_at: "2026-12-12T00:00:00Z", exit_code: 1 });
check("an unheld record still says failed", failed.textContent, "failed");
check("an unheld record takes no pinned class",
      failed.className.includes("pinned"), false);

// The colour rule exists and is not the plain hold's.
check("the pinned hold has its own colour rule",
      /\.badge\.exited\.hold\.pinned\s*\{[^}]*background:/s.test(css), true);

if (failures) {
  console.log(`${failures} failure(s)`);
  process.exit(1);
}
console.log("headbadgehold_check: ok");
