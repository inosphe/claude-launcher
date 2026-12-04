/* The rail row's definition-update mark, run against the real code.

   The session header's `⇧` chip (cflow2def.js) told the attached session
   that its run's definition had moved on disk. The rail did not, so a person
   scanning twenty rows could not see which runs wait on a press
   (claunch-f1og0.1). What has to hold:

   - the mark appears on the row whose rail entry carries the verdict, and
     nowhere else;
   - `differs` (the definition moved and every live frame has a seat) and
     `mismatch` (a frame has no seat — the press would be refused) are drawn
     as DIFFERENT things, which is the whole point of showing them;
   - every other state draws nothing -- an icon on every row is noise;
   - the mark is not pressable: the whole row is already a link to the run
     page and the press lives in the header;
   - the verdict comes from cflow2def.stateOf, not a second copy of the
     mapping, so the two surfaces cannot disagree about the same run.

   The rail painter (app.js applyCflow2Badges) and the verdict
   (cflow2def.js DefinitionUpdateUi) are both the shipped code, sliced out of
   the real files -- not reimplementations. */
const fs = require("fs");
const path = require("path");
const staticDir = path.join(__dirname, "..", "..", "src", "claude_launcher",
                            "web", "static");
const src = fs.readFileSync(path.join(staticDir, "app.js"), "utf8");
const defSrc = fs.readFileSync(path.join(staticDir, "cflow2def.js"), "utf8");
const css = fs.readFileSync(path.join(staticDir, "style.css"), "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function wfGlyphTable() {
  const start = src.indexOf("const WF_GLYPH = {");
  if (start < 0) throw new Error("cannot locate WF_GLYPH in app.js");
  return src.slice(start, src.indexOf("};", start) + 2);
}

/* ---- stub DOM ---- */
function el(tag) {
  const node = {
    tag, className: "", title: "", dataset: {}, children: [],
    listeners: {}, parent: null, href: "",
    appendChild(c) { this.children.push(c); c.parent = this; return c; },
    append(...cs) { for (const c of cs) this.appendChild(c); },
    remove() {
      if (this.parent) {
        this.parent.children.splice(this.parent.children.indexOf(this), 1);
      }
    },
    addEventListener(t, fn) { this.listeners[t] = fn; },
    setAttribute(k, v) { this[k] = v; },
    querySelector(sel) {
      return this.children.find(
        (c) => c.className.split(" ").includes(sel.slice(1))
      ) || null;
    },
    querySelectorAll(sel) {
      if (sel === "li[data-name]") {
        return this.children.filter((c) => c.tag === "li" && c.dataset.name);
      }
      throw new Error(`unexpected selector ${sel}`);
    },
  };
  let text = "";
  Object.defineProperty(node, "textContent", {
    get() { return text; },
    set(v) { text = v; node.children.length = 0; },
  });
  return node;
}

const list = el("ul");
function row(name) {
  const li = el("li");
  li.dataset.name = name;
  list.appendChild(li);
  return li;
}
const document = {
  getElementById: () => null,
  createElement: el,
};

/* The shipped verdict. cflow2def.js is an IIFE that hangs
   `DefinitionUpdateUi` on globalThis and touches no DOM at load, so loading
   it here gives the harness the real stateOf/label rather than a copy. */
const g = { document, toast() {}, console };
g.globalThis = g;
new Function("globalThis", "document", "currentName", "cflow2RailCache",
             defSrc)(g, document, "", {});

const location = { hash: "" };
const ctx = { DefinitionUpdateUi: g.DefinitionUpdateUi };
new Function(
  "exports", "$", "document", "location", "cflow2RailCache", "globalThis",
  [wfGlyphTable(),
   src.slice(src.indexOf("const CFLOW2_CHOOSE_PREFIX ="),
             src.indexOf(";", src.indexOf("const CFLOW2_CHOOSE_PREFIX =")) + 1),
   slice("cflow2RailUserChoices"), slice("cflow2RailMarkState"), slice("cflow2RailLabel"), slice("cflow2RunTag"),
   slice("cflow2RailTip"), slice("applyCflow2Badges")].join("\n") + `
exports.apply = applyCflow2Badges;
exports.setRows = (rows) => { cflow2RailCache = rows; };
`)(ctx, (id) => (id === "session-list" ? list : null),
   document, location, {}, g);

let failures = 0;

/* A stub DOM node is circular (`children[0].parent` points back), so
   `JSON.stringify(node)` throws `TypeError: Converting circular structure to
   JSON`. Every check whose "got" is a node -- and every check whose "got"
   SHOULD be null but isn't, which is exactly the case a red is made of --
   died there instead of printing FAIL, so the gate stayed red without saying
   what was wrong (claunch-oxbjf (3)).

   `describe` renders a node as the thing a person reads off the screen:
   `[span .sess-cflow2-defupd-ready "⇧"]`. Everything else keeps the JSON
   form the checks were written against, so a passing comparison is unchanged
   and the existing expectations did not have to move. */
function describe(v) {
  if (v === null || typeof v !== "object") return JSON.stringify(v);
  if (Array.isArray(v)) return `[${v.map(describe).join(", ")}]`;
  if (v.tag) {
    const cls = v.className ? `.${String(v.className).split(" ").join(".")}` : "";
    const name = v.dataset && v.dataset.name ? `[${v.dataset.name}]` : "";
    return `[${v.tag}${cls}${name}]`;
  }
  return JSON.stringify(v);
}

function check(what, got, want) {
  const gg = describe(got), w = describe(want);
  if (gg !== w) {
    console.error(`FAIL ${what}\n  got  ${gg}\n  want ${w}`);
    failures++;
  }
}

const line = (li) => li.querySelector(".sess-cflow2");
const mark = (li) => (line(li) ? line(li).querySelector(".sess-cflow2-defupd") : null);

const rows = { s1: row("s1"), quiet: row("quiet") };
const running = {
  cwd: "F:/repo", scope: "s1", workflow: "improv-worker-v2", status: "running",
  round: 2, current: ["목표 수립"], owed: [], gated: false,
};

/* 1. The normal case draws nothing: every row already has a description
   line, and a mark meaning "nothing to do" on all of them would be noise. */
ctx.setRows({ s1: running });
ctx.apply();
check("a run with no definition verdict draws no mark", mark(rows.s1), null);
check("a session with no rail entry draws no line", line(rows.quiet), null);

/* 2. differs — the definition moved and every live frame has a seat. */
ctx.setRows({ s1: { ...running,
  definition_update: { state: "differs", workflow: "improv-worker-v2" } } });
ctx.apply();
check("an applicable update draws a mark",
      mark(rows.s1) === null, false);
check("...it wears the ready class",
      mark(rows.s1).className, "sess-cflow2-defupd sess-cflow2-defupd-ready");
check("...it is the same glyph the header chip wears",
      mark(rows.s1).textContent, "⇧");
check("...the hover says what pressing it in the header would do",
      mark(rows.s1).title,
      "workflow definition updated (improv-worker-v2) — press to apply");
check("...and it is not a button: the row is the link",
      [mark(rows.s1).tag, typeof mark(rows.s1).listeners.click,
       Boolean(mark(rows.s1).dataset.bound)],
      ["span", "undefined", false]);

/* 3. mismatch — at least one live frame has no seat in the new definition.
   This is a REFUSAL, and the rail must be able to say so at a glance: it is
   the one verdict whose remedy is "the definition cannot come in". */
ctx.setRows({ s1: { ...running,
  definition_update: { state: "mismatch", workflow: "improv-worker-v2",
    problems: [{ instance: "work@3", node: "work", label: "work",
                 why: "no node with this id in the new definition" }] } } });
ctx.apply();
check("an unappliable update wears the blocked class",
      mark(rows.s1).className, "sess-cflow2-defupd sess-cflow2-defupd-blocked");
check("...and it reads differently from the applicable one",
      mark(rows.s1).className !== "sess-cflow2-defupd sess-cflow2-defupd-ready",
      true);
check("...its hover counts the frames with no seat",
      mark(rows.s1).title,
      "workflow definition updated, but 1 live frame has no seat in it — "
      + "press to see which");

/* 4. Every other state draws nothing. `same` is the ordinary case (the run
   already runs the file on disk); `unmeasured` means this start's sweep did
   not look at this slot; `none` means no live run; `unreadable` means the
   definition could not be reloaded. None of them is something a person can
   act on from the rail. */
for (const state of ["same", "unreadable", "unmeasured", "none"]) {
  ctx.setRows({ s1: { ...running, definition_update: { state } } });
  ctx.apply();
  check(`the '${state}' verdict draws no mark`, mark(rows.s1), null);
}

/* 5. The row's own line still works with the mark on it: the workflow text,
   the link to the run page, and the v2 tag are all still there, and the mark
   was inserted rather than replacing anything. */
ctx.setRows({ s1: { ...running, definition_update: { state: "differs" } } });
ctx.apply();
const parts = line(rows.s1).children.map((c) => c.className || c.tag);
check("the mark joins the row's other parts", parts.includes("sess-cflow2-defupd sess-cflow2-defupd-ready"), true);
check("...the workflow text survives", parts.includes("sess-cflow2-text"), true);
check("...the run link survives", parts.includes("sess-cflow-link"), true);
check("...and the line is still a native link", line(rows.s1).tag, "a");

/* 6. The stylesheet gives the two verdicts different colours. The mark's own
   rule sets no `cursor`: it inherits the pointer from `.sess-cflow2`, which
   is a link to the run page. That pointer is honest -- pressing the row opens
   the run, it does not apply the definition -- so nothing here tries to take
   it away. */
const readyRule = css.slice(css.indexOf("#session-list .sess-cflow2-defupd-ready"));
const blockedRule = css.slice(css.indexOf("#session-list .sess-cflow2-defupd-blocked"));
const readyColour = (readyRule.match(/color:\s*(#[0-9a-f]{6})/i) || [])[1];
const blockedColour = (blockedRule.match(/color:\s*(#[0-9a-f]{6})/i) || [])[1];
check("the stylesheet paints the ready verdict", Boolean(readyColour), true);
check("the stylesheet paints the blocked verdict", Boolean(blockedColour), true);
check("the two verdicts are not the same colour",
      readyColour === blockedColour, false);
check("the ready verdict is the blue the header presses in",
      readyColour, "#79c0ff");
check("the blocked verdict is the amber the header refuses in",
      blockedColour, "#e3b341");

/* The header chip and the rail mark must be the same two colours: the whole
   point of one glyph on two surfaces is that a person learns one colour pair.
   Read them out of the chip's own rules rather than trusting the comment. */
const chipRule = css.slice(css.indexOf(".term-btn.defupdate-chip {"));
const chipBody = chipRule.slice(0, chipRule.indexOf("}"));
const chipColour = (chipBody.match(/color:\s*(#[0-9a-f]{6})/i) || [])[1];
const chipBlockedRule = css.slice(css.indexOf(".term-btn.defupdate-chip.defupdate-blocked"));
const chipBlockedColour = (chipBlockedRule.match(/color:\s*(#[0-9a-f]{6})/i) || [])[1];
check("the ready mark is the header chip's own colour", readyColour, chipColour);
check("the blocked mark is the header chip's own blocked colour",
      blockedColour, chipBlockedColour);

/* 6b. Colour is the SECONDARY signal now (claunch-wlk4s): the blocked verdict
   also wears a diagonal strike, so a reader who has not learned the colour
   pair can still tell "the definition cannot come in" from "press to apply".
   The strike is a `::after` on the mark, and the rail and the header draw the
   same one — one glyph means one thing on both surfaces.

   Pinned as a LAYOUT CONTRACT only: that a strike rule exists on both
   selectors, that it is a line in `currentColor`, that it is angled, and that
   it does not add a box to the rail line (a `::after` with `position:
   absolute` contributes no width). The painted box is measured for real by
   `raildefupdwidth_browser.cjs`, which reads the resolved `::after` off a
   live page — a rule the browser never applies still reads fine as text. */
const strikeBlock = css.slice(css.indexOf("#session-list .sess-cflow2-defupd-blocked::after"));
const strikeBody = strikeBlock.slice(0, strikeBlock.indexOf("}"));
check("the rail's blocked mark declares a strike", Boolean(strikeBody), true);
check("...as a drawn line in the mark's own colour",
      [/border-top:\s*1px\s+solid\s+currentColor/.test(strikeBody)], [true]);
check("...angled across the glyph", /transform:\s*rotate\(/.test(strikeBody), true);
check("...absolutely placed, so it adds no width to the rail line",
      /position:\s*absolute/.test(strikeBody), true);
check("...and it cannot eat the row's click (the row is the link)",
      /pointer-events:\s*none/.test(strikeBody), true);
const chipStrike = css.slice(css.indexOf(".term-btn.defupdate-chip.defupdate-blocked::after"));
check("the header chip draws the same strike",
      /position:\s*absolute/.test(chipStrike.slice(0, chipStrike.indexOf("}"))), true);

/* 7. The rail is narrow, and the mark is one more thing competing for the
   line. Two properties keep it from squeezing the workflow name:
   `flex: none` (it never shrinks) and a glyph + padding budget well under
   the 200px the rail is measured at.

   This pins the LAYOUT CONTRACT only. The rendered width is measured by
   `raildefupdwidth_browser.cjs`, which opens a real page under playwright
   and reads getBoundingClientRect off the drawn mark — that harness is the
   one that can tell a contract from a real box, and it is registered in
   BROWSER_CHECKS. (Playwright is available on this machine; CLAUDE.md's
   browser-harness section names the NODE_PATH. A previous revision of this
   comment claimed it was absent, which was wrong and cost the round a real
   measurement — claunch-oxbjf.) */
const markRule = css.slice(css.indexOf("#session-list .sess-cflow2-defupd {"));
const markBody = markRule.slice(0, markRule.indexOf("}"));
check("the mark never shrinks (flex: none)", /flex:\s*none/.test(markBody), true);
const fontSize = Number((markBody.match(/font-size:\s*(\d+)px/) || [])[1] || 0);
const padX = Number((markBody.match(/padding:\s*0\s+(\d+)px/) || [])[1] || 0);
check("the mark declares a small font size", fontSize > 0 && fontSize <= 12, true);
check("the mark's horizontal padding is a few pixels", padX >= 0 && padX <= 4, true);
check("the mark's own width stays under a tenth of a 200px rail",
      fontSize + padX * 2 < 20, true);


if (failures) {
  console.error(`\n${failures} check(s) failed`);
  process.exit(1);
}
console.log("raildefupdate: all checks passed");
