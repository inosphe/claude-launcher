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

// A wake under way (claunch-dwde7) reads `waking`, not the hold it is
// leaving; the pinned words and class drop while the person's wake runs.
const waking = paint({ held_at: "2026-12-12T00:00:00Z", waking: true });
check("a waking hold says `waking`, not `hold`", waking.textContent, "waking");
check("a waking hold takes the waking class instead of the hold one",
      waking.className, "badge exited waking");
check("a waking hold's title says it is coming back",
      /waking/.test(waking.title) && /conversation resumes/.test(waking.title), true);

const wakingPinned = paint({ held_at: "2026-12-12T00:00:00Z",
                             hold_pinned_at: "2026-12-12T00:00:00Z", waking: true });
check("a waking pinned hold also says `waking`", wakingPinned.textContent, "waking");
check("a waking pinned hold drops the pinned class",
      wakingPinned.className, "badge exited waking");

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
check("waking has its own badge colour rule",
      /\.badge\.exited\.waking\s*\{[^}]*background:/s.test(css), true);

/* ---- the phone bar reads the badge back (claunch-aojyf review) ------------
   `syncMobileBars` takes `#term-status`'s text as the session's status and
   folds it back to `exited` for the controls. A word missing from its list
   stayed a bare status: a pinned hold hid resume (the one move it needs) and
   offered pause on an ended record. The list and the slice are read from the
   shipped app.js like the badge above. */
const mobA = src.indexOf("function syncMobileBars()");
const mobEnd = '  $("mobile-bottom").classList.toggle("empty", !has);\n}';
const mobB = src.indexOf(mobEnd, mobA) + mobEnd.length;
if (mobA < 0 || mobB <= mobA) throw new Error("cannot locate syncMobileBars");
// The real dotClassOf/dotGrade too: the marker class and the dot are part of
// what this bar decides, and a stub would answer for the code under test.
const gradeA = src.indexOf("function dotGrade(");
const gradeEnd = src.indexOf("\n}\n", gradeA) + 3;
const dotA = src.indexOf("function dotClassOf(");
const dotEnd = src.indexOf("\n}\n", dotA) + 3;
const mobileSrc = src.slice(gradeA, gradeEnd) + src.slice(dotA, dotEnd)
  + src.slice(mobA, mobB);

function mobileBars(text, extra = {}) {
  const els = {};
  const mk = (id) => {
    const classes = new Set();
    return {
      id, textContent: "", className: "", classes,
      classList: {
        // A real DOMTokenList refuses a token with a space; the stub must not
        // be softer than the browser or this check cannot see that failure.
        toggle(n, on) { if (/\s/.test(n)) throw new Error(`token contains spaces: ${n}`); on ? classes.add(n) : classes.delete(n); },
        add(n) { if (/\s/.test(n)) throw new Error(`token contains spaces: ${n}`); classes.add(n); },
      },
    };
  };
  for (const id of ["term-status", "m-title", "m-dot", "m-status", "m-resume",
                    "m-zoom", "m-kill", "m-pause", "m-archive", "mb-dot",
                    "mb-name", "mb-meta", "mobile-bottom"]) {
    els[id] = mk(id);
  }
  els["term-status"].textContent = text;
  const named = {
    currentName: "s1",
    sessionsCache: [{ name: "s1", status: "exited", held_at: "t",
                      hold_pinned_at: text === "hold (pinned)" ? "t" : null,
                      ...extra }],
    mobileTitle: () => "s1",
    syncSessionKillControls: () => {},
    profileHarnessLabel: () => "claude",
  };
  new Function(...Object.keys(named), "$", `${mobileSrc}\nreturn syncMobileBars();`)(
    ...Object.values(named), (id) => els[id],
  );
  return {
    badge: els["m-status"].textContent,
    badgeClass: els["m-status"].className,
    dot: els["m-dot"].className,
    resume: els["m-resume"].classes.has("hidden"),
    pause: els["m-pause"].classes.has("hidden"),
    kill: els["m-kill"].classes.has("hidden"),
  };
}

const mobileHeld = mobileBars("hold");
check("a plain hold on the phone bar keeps resume and hides pause",
      [mobileHeld.badge, mobileHeld.resume, mobileHeld.pause],
      ["hold", false, true]);

const mobileWaking = mobileBars("waking", { waking: true });
check("a waking hold on the phone bar keeps resume and hides pause",
      [mobileWaking.badge, mobileWaking.resume, mobileWaking.pause],
      ["waking", false, true]);
check("the phone bar's waking dot takes the waking marker",
      mobileWaking.dot, "dot exited waking");
check("the phone bar's waking badge carries the waking class",
      mobileWaking.badgeClass, "badge exited waking");

const mobilePinned = mobileBars("hold (pinned)");
check("a pinned hold still shows the header's words on the phone bar",
      mobilePinned.badge, "hold (pinned)");
check("a pinned hold keeps resume — the one move it needs",
      mobilePinned.resume, false);
check("a pinned hold does not offer pause on an ended record",
      mobilePinned.pause, true);
check("the phone bar's dot takes the hold marker, not a spaced token",
      mobilePinned.dot, "dot exited hold");
check("the phone bar's badge keeps the exited class and the pinned tone",
      mobilePinned.badgeClass, "badge exited hold pinned");

if (failures) {
  console.log(`${failures} failure(s)`);
  process.exit(1);
}
console.log("headbadgehold_check: ok");
