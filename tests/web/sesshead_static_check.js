/* The session panel is two layers (claunch-arhf5.1.2): a head the 2s poll
   leaves where it is, and a body it rebuilds.

   Why this needs a harness rather than a comment: the head holds a button
   whose press handler is bound when the head is built, and the panel's own
   float toggle is one of them. morphPanel rebuilds whatever serializes
   differently, and the head always does — its status chip and its branch line
   move while a session works — so every poll swapped the head for a fresh
   node and dropped the press that was in flight with it. Four things must
   hold, and each is a function this file drives against a stub DOM:

     layers  -- the two layers are FOUND in the panel, not remembered in a
                variable: a panel that was emptied gets new ones, one that was
                not keeps the ones it has, and the head is always above the
                body even when the body was made first (the "loading…" note);
     sig     -- what the head is BUILT from ignores the values that move with
                every poll (status, working directory, branch) and follows the
                ones that change its structure (subject, radio, the
                arrangement, the mesh handle);
     sync    -- the values that move are written into the nodes that stand.
                Only the branch line is replaced, and only when what it says
                differs: keeping the head's nodes is the whole point;
     writers -- the three places that used to empty #sess-view now empty what
                they mean: closing the panel takes both layers, the error
                paragraph and the loading note take the body alone. And the
                poll morphs the BODY, rebuilding the head only when the
                signature moved.

   renderSession itself is not driven here — it builds a dozen sections that
   belong to a dozen other harnesses. The source checks under `writers` are
   what hold its routing, and detailfloat_browser.cjs drives it end to end in
   a browser with the float toggle in the head. */
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                         "web", "static");
const app = fs.readFileSync(path.join(STATIC, "app.js"), "utf8").replace(/\r\n/g, "\n");

function slice(name) {
  const start = app.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = app.indexOf("{", start); j < app.length; j++) {
    if (app[j] === "{") depth++;
    else if (app[j] === "}") { depth--; if (!depth) return app.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}
/* The layer names are read out of app.js rather than retyped: a harness that
   copies the constant it is checking tests its own copy. */
function constLine(name) {
  const m = app.match(new RegExp(`^const ${name} = .*$`, "m"));
  if (!m) throw new Error(`cannot locate const ${name} in app.js`);
  return m[0] + "\n";
}

/* ---- stub DOM ---------------------------------------------------------- */
function node(tag) {
  const n = {
    tag, nodeType: 1, kids: [], text: null, dataset: {}, title: "", type: "",
    disabled: false, parentNode: null,
    appendChild(c) { n.kids.push(c); c.parentNode = n; return c; },
    insertBefore(c, ref) {
      const at = n.kids.indexOf(ref);
      if (at < 0) n.kids.push(c); else n.kids.splice(at, 0, c);
      c.parentNode = n;
      return c;
    },
    addEventListener() {},
    replaceWith(fresh) {
      const at = n.parentNode ? n.parentNode.kids.indexOf(n) : -1;
      if (at < 0) return;
      n.parentNode.kids[at] = fresh;
      fresh.parentNode = n.parentNode;
      n.parentNode = null;
    },
    /* Only the two selector shapes this file needs; a third would be a sign
       the harness is testing something that is not the panel's layering. */
    querySelector(sel) {
      const walk = (m) => {
        for (const c of m.kids) {
          if (matches(c, sel)) return c;
          const hit = walk(c);
          if (hit) return hit;
        }
        return null;
      };
      return walk(n);
    },
    contains(other) {
      if (other === n) return true;
      return n.kids.some((c) => c.contains && c.contains(other));
    },
    get childNodes() { return n.kids; },
    get firstChild() { return n.kids.length ? n.kids[0] : null; },
    get children() { return n.kids; },
    get className() { return [...n.classes].join(" "); },
    set className(v) { n.classes = new Set(String(v || "").split(/\s+/).filter(Boolean)); },
    get textContent() {
      if (n.text !== null) return n.text;
      return n.kids.map((c) => c.textContent).join("");
    },
    set textContent(v) { n.text = String(v); n.kids = []; },
    get innerHTML() { return ""; },
    set innerHTML(v) { n.kids = []; n.text = null; },
    /* Deterministic and complete enough for the comparison syncSessHead
       makes: tag, class list, the one data attribute this panel marks, text. */
    get outerHTML() {
      const cls = n.className ? ` class="${n.className}"` : "";
      const part = n.dataset.sessPart ? ` data-sess-part="${n.dataset.sessPart}"` : "";
      return `<${n.tag}${cls}${part}>${n.textContent}</${n.tag}>`;
    },
  };
  n.classes = new Set();
  n.classList = {
    add: (...cs) => cs.forEach((c) => n.classes.add(c)),
    remove: (...cs) => cs.forEach((c) => n.classes.delete(c)),
    contains: (c) => n.classes.has(c),
    toggle: (c, on) => (on ? n.classes.add(c) : n.classes.delete(c)),
  };
  return n;
}
function matches(n, sel) {
  const attr = sel.match(/^\[data-sess-part="(.+)"\]$/);
  if (attr) return n.dataset.sessPart === attr[1];
  if (sel[0] === ".") return n.className.split(" ").includes(sel.slice(1));
  return false;
}
const document = { createElement: (tag) => node(tag) };
const byId = new Map();
function $(id) { return byId.get(id) || null; }

/* ---- the state sessHeadSig reads --------------------------------------- */
const state = {
  currentName: "d1", sessName: "d1", narrow: false, onScreen: true,
  rail: "detail", handle: null,
};
const floatPaints = [];
/* The branch line's own drawing is the rail's (sesshandle_check and the rail
   harnesses cover it); here it only has to say what it was given, so the
   replace-only-when-changed rule below is measurable. */
function cwdLine(s) {
  const n = document.createElement("span");
  n.className = "sess-cwd";
  n.textContent = `${s && s.cwd ? s.cwd : ""}|${s && s.branch ? s.branch : ""}`;
  return n;
}

const ctx = {};
new Function(
  "exports", "document", "el", "$", "state", "floatPaints", "cwdLine",
  `let currentName = state.currentName, sessName = state.sessName;
   const MOBILE_MQ = { get matches() { return state.narrow; } };
   function sessLayoutFor() { return { rail: state.rail }; }
   function terminalOnScreen() { return state.onScreen; }
   function handleTag() { return state.handle; }
   function paintDetailFloat(btn, name) { floatPaints.push([btn && btn.id, name]); }
   ${slice("el")}
   ${constLine("SESS_HEAD_LAYER")}
   ${constLine("SESS_BODY_LAYER")}
   ${slice("sessLayer")}
   ${slice("sessHeadNode")}
   ${slice("sessBodyNode")}
   ${slice("sessHeadSig")}
   ${slice("syncSessHead")}
   ${slice("clearSessView")}
   ${slice("sessLoadingNote")}
   ${slice("sameSetupTitle")}
   ${slice("spawnTitle")}
   Object.assign(exports, {
     headNode: sessHeadNode, bodyNode: sessBodyNode, sig: sessHeadSig,
     sync: syncSessHead, clear: clearSessView, loading: sessLoadingNote,
     sameTitle: sameSetupTitle, spawnTitle,
     setCtx: (patch) => {
       if ("currentName" in patch) { currentName = patch.currentName; state.currentName = patch.currentName; }
       if ("sessName" in patch) { sessName = patch.sessName; state.sessName = patch.sessName; }
       if ("narrow" in patch) state.narrow = patch.narrow;
       if ("onScreen" in patch) state.onScreen = patch.onScreen;
       if ("rail" in patch) state.rail = patch.rail;
       if ("handle" in patch) state.handle = patch.handle;
     },
   });`)(ctx, document, (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}, $, state, floatPaints, cwdLine);

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) return;
  failures++;
  console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
}

/* ---- layers ------------------------------------------------------------ */
const view = node("div");
const head = ctx.headNode(view);
const body = ctx.bodyNode(view);
check("the head is found, not made again", ctx.headNode(view) === head, true);
check("the body is found, not made again", ctx.bodyNode(view) === body, true);
check("they are two different nodes", head === body, false);
check("the head is above the body", view.kids.indexOf(head) < view.kids.indexOf(body), true);

/* A body made first (the "loading…" note, drawn before any meta answers) must
   still end up below a head made later. */
const fresh = node("div");
const lateBody = ctx.bodyNode(fresh);
const lateHead = ctx.headNode(fresh);
check("a head made after a body still goes first",
      [fresh.kids.length, fresh.kids[0] === lateHead, fresh.kids[1] === lateBody],
      [2, true, true]);

/* Emptying the panel is how closing it works, and the next draw must not
   write into the nodes that left with it. */
view.innerHTML = "";
check("an emptied panel gets a new head", ctx.headNode(view) === head, false);
byId.set("sess-view", view);
ctx.clear();
check("closing empties both layers", view.kids, []);
ctx.loading();
check("the loading note makes a body and no head", [view.kids.length, view.kids[0].className],
      [1, "sess-body-layer"]);
check("...and puts the note inside it", view.kids[0].kids[0].className, "wf-note");
check("...saying what it is waiting for", view.kids[0].kids[0].textContent, "loading…");
byId.delete("sess-view");

/* ---- sig: what the head is built from ---------------------------------- */
ctx.setCtx({ currentName: "d1", sessName: "d1", narrow: false, onScreen: true,
             rail: "detail", handle: null });
const S = { name: "d1", status: "running", cwd: "/w", branch: "b1" };
const sig = ctx.sig(S, "d1");
check("a poll that only moves the status keeps the head",
      ctx.sig({ ...S, status: "exited" }, "d1"), sig);
check("...a poll that only moves the branch keeps the head",
      ctx.sig({ ...S, branch: "b2" }, "d1"), sig);
check("...a poll that only moves the directory keeps the head",
      ctx.sig({ ...S, cwd: "/elsewhere" }, "d1"), sig);
check("another subject rebuilds it", ctx.sig({ ...S, name: "d2" }, "d2") === sig, false);
ctx.setCtx({ rail: "wf" });
check("another radio rebuilds it", ctx.sig(S, "d1") === sig, false);
ctx.setCtx({ rail: "detail" });
check("...and back again is the signature it had", ctx.sig(S, "d1"), sig);
/* The docked arrangement drops the verbs the terminal already offers, so a
   head built for one arrangement is not the head for the other. */
ctx.setCtx({ currentName: "d2" });
check("another terminal on screen rebuilds it", ctx.sig(S, "d1") === sig, false);
ctx.setCtx({ currentName: "d1" });
ctx.setCtx({ narrow: true });
check("the phone arrangement rebuilds it", ctx.sig(S, "d1") === sig, false);
ctx.setCtx({ narrow: false });
ctx.setCtx({ onScreen: false });
check("a page covering the terminal rebuilds it", ctx.sig(S, "d1") === sig, false);
ctx.setCtx({ onScreen: true });
ctx.setCtx({ handle: { text: "w1" } });
check("a mesh handle learned later rebuilds it", ctx.sig(S, "d1") === sig, false);
ctx.setCtx({ handle: null });
check("...and forgetting it goes back", ctx.sig(S, "d1"), sig);

/* ---- sync: the values that move, written where they stand ------------- */
function paintHead(s) {
  const layer = node("div");
  const headNode = node("div");
  headNode.className = "wf-head sess-head";
  const badge = node("span");
  badge.className = `badge ${s.status || ""}`;
  badge.textContent = s.status || "?";
  badge.dataset.sessPart = "status";
  headNode.appendChild(badge);
  const line = cwdLine(s);
  line.dataset.sessPart = "cwd";
  headNode.appendChild(line);
  const spawn = node("button");
  spawn.className = "wf-btn approve";
  spawn.dataset.sessPart = "spawn";
  headNode.appendChild(spawn);
  const same = node("button");
  same.dataset.sessPart = "same";
  headNode.appendChild(same);
  const code = node("button");
  code.dataset.sessPart = "code";
  headNode.appendChild(code);
  const float = node("button");
  float.id = "sess-detailfloat";
  float.dataset.sessPart = "float";
  headNode.appendChild(float);
  layer.appendChild(headNode);
  return { layer, headNode, badge, spawn, same, code, float };
}
const drawn = paintHead(S);
ctx.sync(drawn.layer, { ...S, status: "exited" });
check("the status is written into the chip that stands", drawn.badge.textContent, "exited");
check("...and its class follows", drawn.badge.className, "badge exited");
check("...without the head being rebuilt", drawn.layer.kids[0] === drawn.headNode, true);
check("an exited session's Spawn is refused", drawn.spawn.disabled, true);
check("...and says why", drawn.spawn.title, "an exited session cannot spawn children");
check("...as does Spawn same setup", drawn.same.title,
      "the new session wizard, filled with the role, mesh, workflow, task, "
      + "worktree and prompt packs this session was created with");
const lineBefore = drawn.headNode.children[1];
ctx.sync(drawn.layer, { ...S, status: "running" });
check("a poll that moved nothing leaves the branch line alone",
      drawn.headNode.children[1] === lineBefore, true);
ctx.sync(drawn.layer, { ...S, branch: "b2" });
const lineAfter = drawn.headNode.children[1];
check("a moved branch replaces the line", lineAfter === lineBefore, false);
check("...with the value it moved to", lineAfter.textContent, "/w|b2");
check("...in the place it stood", drawn.headNode.children[1] === lineAfter, true);
check("...and the head itself is still the one on the page",
      drawn.layer.kids[0] === drawn.headNode, true);
check("the toggle is asked to repaint, by the panel's subject",
      floatPaints[floatPaints.length - 1], ["sess-detailfloat", "d1"]);
const noCwd = paintHead({ ...S, cwd: "" });
ctx.sync(noCwd.layer, { ...S, cwd: "" });
check("a session with no directory turns VS Code off", noCwd.code.disabled, true);
check("...and says why", noCwd.code.title, "this session has no directory");

/* ---- writers: where the panel is emptied ------------------------------ */
check("the poll rebuilds the body and not the page",
      /const before = body\.childNodes \? \[\.\.\.body\.childNodes\] : \[\];/.test(app)
      && /if \(morph\) morphPanel\(body, view, before\);/.test(app),
      true);
check("the head is rebuilt only when its signature moves",
      /if \(head\.dataset\.sig !== sig\) \{[\s\S]{0,200}\} else \{\n\s+syncSessHead\(head, s\);/.test(app),
      true);
check("closing the panel takes both layers",
      /function dropDetail\(\)[\s\S]{0,1200}clearSessView\(\);/.test(app), true);
check("the meta error leaves the head and fills the body",
      /if \(!resp\.ok\) \{[\s\S]{0,300}const body = sessBodyNode\(\$\("sess-view"\)\);/.test(app),
      true);
check("another subject's panel waits in the body",
      /if \(kept\) renderSession\(kept\);\n\s+else sessLoadingNote\(\);/.test(app), true);
check("nothing empties #sess-view by hand any more",
      /sess-view"\)\.innerHTML/.test(app), false);

if (failures) { console.log(`${failures} check(s) failed`); process.exit(1); }
console.log("all head/body split checks passed");
