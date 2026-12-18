/* Canvas panel windows (claunch-canvas-implement-lntx1.5, contract
   `claunch-canvas-view-mode-e6w1s` 2단계): a pane button on a canvas tile's
   header opens that session's pane as a window on the canvas, and the page
   does not change.

   What has to hold:
     header     -- every pane button on a tile (run included) opens a window
                   of the tile's session through the page's `pane` hook; the
                   address stays where it was and nothing is forwarded to the
                   session screen.
     toggle     -- the lit button closes its window; the threads and QA
                   buttons share one conversation window the way the session
                   screen's split does (one adds its column, "both" loses one).
     instances  -- two sessions' windows of the same kind are two pane
                   instances, each drawn for its own session; closing one
                   unmounts only that one.
     cards      -- showPanel brings the tile and the window up together and
                   never closes anything.
     presets    -- a preset carries its windows (box, scale, mode, rank) and a
                   reload restores them; a format-1 blob is still read, with
                   no windows; a window whose tile is gone is not restored.
     modules    -- each pane module is a factory whose `create()` makes an
                   instance of its own, and a conversation instance made by
                   create() holds its own threads and QA panes.
     wiring     -- app.js hands the page the `pane` hook, and the card openers
                   go to the canvas first while it covers the page. */
const assert = require("assert/strict");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const STATIC = path.join(__dirname, "../../src/claude_launcher/web/static");
const read = (f) => fs.readFileSync(path.join(STATIC, f), "utf8").replace(/\r\n/g, "\n");
const app = read("app.js");
const canvasSrc = read("canvas-page.js");
const poolSrc = read("float-pool.js");
const frameSrc = read("split-frame.js");
const talkSrc = read("talk-pane.js");

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

/* ---- stub DOM ---------------------------------------------------------- */
const BOARD_BOX = { width: 1400, height: 900, top: 0, left: 0, right: 1400, bottom: 900 };

function matches(n, sel) {
  if (!sel || !n || !n.classes) return false;
  if (sel.includes(",")) return sel.split(",").some((s) => matches(n, s.trim()));
  if (sel === "[data-sh]") return n.dataset && n.dataset.sh != null;
  const sh = /^\[data-sh="([^"]+)"\]$/.exec(sel);
  if (sh) return !!n.dataset && n.dataset.sh === sh[1];
  if (sel.startsWith("[")) return false;
  if (sel.startsWith(".")) return n.classes.has(sel.slice(1));
  return n.tag === sel || n.classes.has(sel);
}

function findAll(root, sel) {
  const out = [];
  const walk = (n) => {
    for (const k of n.kids || []) { if (matches(k, sel)) out.push(k); walk(k); }
  };
  walk(root);
  return out;
}

function node(tag) {
  const n = {
    tag, tagName: String(tag).toUpperCase(), kids: [], text: "", classes: new Set(),
    handlers: {}, attrs: {}, dataset: {}, parentNode: null, hidden: false, value: "",
    title: "", type: "", disabled: false, checked: false,
    style: { zIndex: "", width: "", height: "", right: "", bottom: "", zoom: "",
             setProperty() {}, removeProperty() {} },
    getBoundingClientRect: () => BOARD_BOX,
    setAttribute(k, v) { n.attrs[k] = String(v); },
    getAttribute(k) { return k in n.attrs ? n.attrs[k] : null; },
    removeAttribute(k) { delete n.attrs[k]; },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = n; n.kids.push(c); return c;
    },
    append(...cs) { for (const c of cs) n.appendChild(c); },
    insertBefore(c, ref) {
      if (c.parentNode) c.parentNode.removeChild(c);
      const at = ref ? n.kids.indexOf(ref) : -1;
      c.parentNode = n;
      if (at < 0) n.kids.push(c); else n.kids.splice(at, 0, c);
      return c;
    },
    replaceChildren(...cs) {
      for (const k of n.kids) k.parentNode = null;
      n.kids = [];
      for (const c of cs) n.appendChild(c);
    },
    removeChild(c) { n.kids = n.kids.filter((k) => k !== c); c.parentNode = null; return c; },
    remove() { if (n.parentNode) n.parentNode.removeChild(n); },
    contains(c) { for (let p = c; p; p = p.parentNode) if (p === n) return true; return false; },
    addEventListener(k, fn) { (n.handlers[k] ||= []).push(fn); },
    removeEventListener(k, fn) { n.handlers[k] = (n.handlers[k] || []).filter((f) => f !== fn); },
    fire(k, ev) { (n.handlers[k] || []).forEach((fn) => fn(ev || {})); },
    querySelector(sel) {
      if (sel.startsWith(":scope > ")) {
        return n.kids.find((k) => matches(k, sel.slice(":scope > ".length))) || null;
      }
      return findAll(n, sel)[0] || null;
    },
    querySelectorAll(sel) { return findAll(n, sel); },
    closest(sel) { for (let p = n; p; p = p.parentNode) if (matches(p, sel)) return p; return null; },
    setPointerCapture() {}, releasePointerCapture() {}, focus() {},
  };
  n.classList = {
    add: (...c) => c.forEach((x) => n.classes.add(x)),
    remove: (...c) => c.forEach((x) => n.classes.delete(x)),
    toggle: (c, on) => {
      const want = on === undefined ? !n.classes.has(c) : !!on;
      if (want) n.classes.add(c); else n.classes.delete(c);
      return want;
    },
    contains: (c) => n.classes.has(c),
  };
  Object.defineProperty(n, "children", { get: () => n.kids });
  Object.defineProperty(n, "firstChild", { get: () => n.kids[0] || null });
  Object.defineProperty(n, "nextSibling", {
    get: () => {
      const p = n.parentNode;
      if (!p) return null;
      return p.kids[p.kids.indexOf(n) + 1] || null;
    },
  });
  Object.defineProperty(n, "className", {
    get: () => [...n.classes].join(" "),
    set: (v) => { n.classes = new Set(String(v).split(/\s+/).filter(Boolean)); },
  });
  Object.defineProperty(n, "textContent", {
    get: () => n.text,
    set: (v) => { n.text = String(v); n.kids = []; },
  });
  Object.defineProperty(n, "innerHTML", {
    get: () => n.text, set: (v) => { n.text = String(v); n.kids = []; },
  });
  return n;
}

/* The pane buttons a tile's header carries, by the name the session screen's
   copy has as its id (session-header.js keeps it as `data-sh` on a tile). */
const PANE_BUTTONS = {
  "term-splitbtn": "run", "term-simsbtn": "sims", "term-categorybtn": "category",
  "term-chartbtn": "chart", "term-rebrief": "packs", "term-subprocbtn": "subprocs",
  "term-clibtn": "cli", "term-vmbtn": "vm", "term-wrapupbtn": "wrapup",
  "term-planbtn": "plan", "term-chatbtn": "chat", "term-qabtn": "qa",
  "term-threadsbtn": "threads", "term-workbtn": "work",
  "term-beadstreebtn": "beadstree",
  // The two a tile used to carry to the session screen (claunch-1ltfz.2).
  "term-fleetbtn": "fleet", "term-brief": "briefing",
};
const KINDS = ["run", "chart", "threads", "qa", "both", "sims", "category", "packs",
  "subprocs", "cli", "vm", "wrapup", "plan", "work", "beadstree", "chat", "briefing", "fleet"];
/* The page's own pane table (app.js HEADER_PANES, claunch-1ltfz.2): a tile
   reads which of its controls open a pane from it, through hooks.panes. */
const HEADER_PANES = (() => {
  const a = app.indexOf("const HEADER_PANES = {");
  const b = a < 0 ? -1 : app.indexOf("};", a) + 2;
  try { return a < 0 ? {} : new Function(app.slice(a, b) + "\nreturn HEADER_PANES;")(); }
  catch { return {}; }
})();

/* ---- a sandbox --------------------------------------------------------- */
function build(o = {}) {
  const store = o.store || new Map();
  const session = o.session || new Map();
  const storage = (map) => ({
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  });
  const nodes = { "canvas-view": node("div") };
  const loc = { hash: o.hash || "#/canvas?project=claunch" };
  const forwarded = [];
  // What the page asked its `pane` hook for, and what it took down again.
  const mounts = [];
  const paneHook = (kind, body, name, opts) => {
    const m = { kind, body, name, opts, live: true, modes: [kind] };
    mounts.push(m);
    body.replaceChildren(node("div"));
    return {
      kind,
      setMode: (k) => { m.modes.push(k); },
      unmount: () => { m.live = false; body.replaceChildren(); },
    };
  };
  const SessionHeaderStub = {
    mount(host) {
      const root = node("div");
      const byId = {};
      for (const id of [...Object.keys(PANE_BUTTONS), "term-title", "term-conn", "term-blockbar"]) {
        const b = node("button");
        b.dataset.sh = id;
        byId[id] = b;
        root.append(b);
      }
      // The CLI|HTML pair: a fieldset with two radios, as index.html has it.
      const view = node("fieldset");
      view.dataset.sh = "term-view";
      for (const value of ["cli", "html"]) {
        const label = node("label");
        const input = node("input");
        input.type = "radio";
        input.value = value;
        input.checked = value === "cli";
        label.append(input);
        view.append(label);
      }
      byId["term-view"] = view;
      root.append(view);
      host.append(root);
      return { root, find: (id) => byId[id] || null };
    },
  };
  const doc = {
    hidden: false,
    createElement: (tag) => node(tag),
    getElementById: (id) => nodes[id] || null,
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  const ctx = vm.createContext({
    document: doc,
    location: loc,
    localStorage: storage(store),
    sessionStorage: storage(session),
    console: { log: () => {}, warn: () => {}, error: () => {} },
    Math, Date: { now: () => 1700000000000 }, JSON, Number, String, Array, Object, Set, Map,
    Boolean, Promise,
    setTimeout: () => 0,
    clearTimeout: () => {},
    requestAnimationFrame: () => 0,
    addEventListener: () => {},
    removeEventListener: () => {},
    sessionsCache: [
      { name: "s1", status: "running", project: "claunch" },
      { name: "s2", status: "running", project: "claunch" },
    ],
    railMetaText: () => "",
    BASE: "/",
    SessionHeader: SessionHeaderStub,
  });
  vm.runInContext(poolSrc, ctx);
  vm.runInContext(frameSrc, ctx);
  vm.runInContext(canvasSrc, ctx);
  const spec = {
    api: async () => ({ ok: true, status: 200, json: async () => ({ answers: {} }) }),
    forward: (name, id, value) => forwarded.push({ name, id, value }),
    // app.js hands over its pane table and openHeaderPane(id, name, "canvas"),
    // which toggles the tile session's window on this page.
    panes: () => HEADER_PANES,
    openPane: (id, name) => ctx.CanvasPage.togglePanel(name, HEADER_PANES[id]),
  };
  Object.assign(spec, o.spec || {});
  if (!o.noPane) {
    spec.pane = paneHook;
    spec.paneKinds = () => KINDS.slice();
    spec.paneTitle = (k) => k;
  }
  ctx.CanvasPage.create(spec);
  return { ctx, page: ctx.CanvasPage, nodes, store, session, loc, forwarded, mounts };
}

function tileNode(view, name) {
  return findAll(view, "canvas-tile").find((n) => n.dataset.session === name) || null;
}

/* A press on a tile header's pane button, as the browser delivers it: the
   click reaches the header's root with the button as its target. */
function press(b, name, id) {
  const tile = tileNode(b.nodes["canvas-view"], name);
  const hostRoot = tile && findAll(tile, "canvas-tile-head")[0];
  const root = hostRoot && hostRoot.kids[0];
  const btn = root && root.kids.find((k) => k.dataset.sh === id);
  if (!btn) throw new Error(`no ${id} on ${name}'s tile`);
  root.fire("click", { target: btn, preventDefault() {} });
  return btn;
}

const live = (mounts, kind, name) => mounts.filter((m) => m.live && m.kind === kind && m.name === name);

/* ---- header: every pane button opens a window, and the page stays ------- */
{
  const b = build();
  const { page, loc, forwarded, mounts } = b;
  page.open("claunch");
  page.openTile("s1");
  check("the tile is up", page.sessions.includes("s1"), page.sessions);
  check("the tile carries the session's header copy",
        !!findAll(tileNode(b.nodes["canvas-view"], "s1"), "canvas-tile-head")[0]);

  const before = loc.hash;
  const btn = press(b, "s1", "term-threadsbtn");
  check("the threads button opens a threads window of the tile's session",
        live(mounts, "threads", "s1").length === 1,
        mounts.map((m) => [m.kind, m.name, m.live]));
  check("...and the address does not move", loc.hash === before, loc.hash);
  check("...and nothing is forwarded to the session screen", forwarded.length === 0, forwarded);
  check("...and the button reads pressed", btn.attrs["aria-pressed"] === "true", btn.attrs);
  const w = page.panel("s1", "threads");
  check("the window is on the board", !!(w && w.node && w.node.parentNode), !!w);
  check("the window is a split frame", !!(w && w.node.querySelector(".split-frame")));

  // Every other pane button, run included (the user's scope pick).
  for (const [id, kind] of Object.entries(PANE_BUTTONS)) {
    if (kind === "threads" || kind === "qa") continue;
    press(b, "s1", id);
    check(`the ${id} button opens a ${kind} window`, live(mounts, kind, "s1").length === 1,
          mounts.filter((m) => m.kind === kind).map((m) => [m.name, m.live]));
  }
  check("no press was forwarded to the session screen", forwarded.length === 0, forwarded);
  check("the page's pane table is the buttons this check presses",
        JSON.stringify(HEADER_PANES) === JSON.stringify(PANE_BUTTONS), HEADER_PANES);
  check("one window per pane slot (the conversation window is one)",
        page.panels.length === Object.keys(PANE_BUTTONS).length - 1, page.panels);
}

/* ---- toggle ------------------------------------------------------------- */
{
  const b = build();
  const { page, mounts } = b;
  page.open("claunch");
  page.openTile("s1");

  press(b, "s1", "term-planbtn");
  check("plan opens", page.panelShows("s1", "plan"));
  const planBtn = press(b, "s1", "term-planbtn");
  check("the lit plan button closes its window", !page.panelShows("s1", "plan"), page.panels);
  check("...and its instance is unmounted", live(mounts, "plan", "s1").length === 0);
  check("...and the button reads not pressed", planBtn.attrs["aria-pressed"] === "false",
        planBtn.attrs);

  press(b, "s1", "term-threadsbtn");
  press(b, "s1", "term-qabtn");
  const talk = page.panel("s1", "qa");
  check("the QA button on a threads window makes it 'both', one window",
        talk && talk.kind === "both" && page.panels.length === 1, page.panels);
  check("...and the instance was asked for that mode",
        mounts.find((m) => m.live && m.name === "s1").modes.includes("both"),
        mounts.map((m) => m.modes));
  check("in 'both' both buttons read on",
        page.panelShows("s1", "threads") && page.panelShows("s1", "qa"));
  press(b, "s1", "term-threadsbtn");
  check("the threads button in 'both' leaves QA alone",
        page.panel("s1", "qa").kind === "qa" && page.panels.length === 1, page.panels);
  press(b, "s1", "term-qabtn");
  check("the QA button on a QA window closes it", page.panels.length === 0, page.panels);

  // The window's own × is the same close.
  press(b, "s1", "term-vmbtn");
  const vmw = page.panel("s1", "vm");
  vmw.node.querySelector(".split-frame-close").fire("click", {});
  check("the window's × closes it", !page.panel("s1", "vm") && live(mounts, "vm", "s1").length === 0);
}

/* ---- instances: two sessions, one kind ---------------------------------- */
{
  const b = build();
  const { page, mounts } = b;
  page.open("claunch");
  page.openTile("s1");
  page.openTile("s2");
  press(b, "s1", "term-threadsbtn");
  press(b, "s2", "term-threadsbtn");
  press(b, "s1", "term-splitbtn");
  press(b, "s2", "term-splitbtn");
  check("two sessions' threads windows are two instances",
        live(mounts, "threads", "s1").length === 1 && live(mounts, "threads", "s2").length === 1,
        mounts.map((m) => [m.kind, m.name, m.live]));
  check("two sessions' run windows are two instances",
        live(mounts, "run", "s1").length === 1 && live(mounts, "run", "s2").length === 1);
  const r1 = live(mounts, "run", "s1")[0];
  const r2 = live(mounts, "run", "s2")[0];
  check("each instance draws into its own window", r1.body !== r2.body);
  press(b, "s1", "term-splitbtn");
  check("closing s1's run window leaves s2's drawing", !r1.live && r2.live);

  // A press raises the window over the tiles, on the tiles' band.
  const t2 = page.panel("s2", "threads");
  const z0 = Number(t2.node.style.zIndex);
  t2.node.fire("pointerdown", {});
  check("a press raises the window", Number(t2.node.style.zIndex) > z0,
        [z0, t2.node.style.zIndex]);

  // Closing a tile closes its windows, and only its own.
  page.closeTile("s2");
  check("closing a tile closes its session's windows",
        !page.panels.some((w) => w.session === "s2") && live(mounts, "threads", "s2").length === 0,
        page.panels);
  check("...and leaves the other session's", page.panelShows("s1", "threads"));

  // Leaving the canvas stops what the windows draw; coming back draws them.
  page.stop();
  check("leaving the canvas unmounts every window's instance",
        mounts.every((m) => !m.live), mounts.filter((m) => m.live).map((m) => [m.kind, m.name]));
  page.open("claunch");
  check("coming back draws the windows again", live(mounts, "threads", "s1").length === 1,
        mounts.map((m) => [m.kind, m.name, m.live]));
}

/* ---- cards: showPanel ---------------------------------------------------- */
{
  const b = build();
  const { page, mounts } = b;
  page.open("claunch");
  const w = page.showPanel("s2", "qa");
  check("a card opens the session's tile with the window",
        page.sessions.includes("s2") && w && page.panelShows("s2", "qa"),
        { tiles: page.sessions, panels: page.panels });
  page.showPanel("s2", "qa");
  check("a second card press never closes it", page.panelShows("s2", "qa"));
  page.showPanel("s2", "threads");
  check("a threads card on a QA window makes it 'both'",
        page.panel("s2", "threads").kind === "both" && page.panels.length === 1, page.panels);
  check("showPanel off the canvas answers null and opens nothing",
        (() => { page.stop(); return page.showPanel("s1", "plan") === null; })());
  check("no instance was made off the canvas", live(mounts, "plan", "s1").length === 0);
}

/* ---- no pane hook: the press stays on the canvas ------------------------ */
/* Since claunch-1ltfz.4 nothing is carried to the session screen
   (forwardHeaderPress is gone): a page that cannot draw the pane opens no
   window, and the press goes nowhere else either. */
{
  const b = build({ noPane: true });
  const { page, forwarded } = b;
  page.open("claunch");
  page.openTile("s1");
  press(b, "s1", "term-threadsbtn");
  check("a page with no pane hook opens nothing and forwards nothing",
        forwarded.length === 0 && page.panels.length === 0, forwarded);
}

/* ---- presets ------------------------------------------------------------ */
{
  const store = new Map();
  const session = new Map();
  {
    const b = build({ store, session });
    const { page } = b;
    page.open("claunch");
    page.openTile("s1");
    page.openTile("s2");
    press(b, "s1", "term-threadsbtn");
    press(b, "s1", "term-qabtn");          // -> both
    press(b, "s2", "term-splitbtn");
    const w = page.panel("s1", "threads");
    w.box = { w: 500, h: 400, right: 300, bottom: 40 };
    w.node.querySelector(".split-frame-scalebtn:last-child");
    // A+ once: the scale is saved with the window.
    const up = findAll(w.node, "split-frame-scalebtn")[1];
    up.fire("click", {});
    page.panel("s2", "run").node.fire("pointerdown", {});
    page.stop();
  }
  const blob = JSON.parse(store.get("claunch_canvaslayout:/"));
  check("the layout blob is format 2", blob.v === 2, blob.v);
  const saved = blob.projects.claunch.presets[0].panels;
  check("the preset carries its windows", Array.isArray(saved) && saved.length === 2, saved);
  const talkSaved = saved.find((p) => p.session === "s1");
  check("...with the conversation window's mode", talkSaved && talkSaved.kind === "both", talkSaved);
  check("...its box", talkSaved && talkSaved.w === 500 && talkSaved.h === 400, talkSaved);
  check("...its scale", talkSaved && Math.abs(talkSaved.scale - 1.1) < 1e-9, talkSaved);
  const runSaved = saved.find((p) => p.session === "s2");
  check("...and its rank", runSaved && talkSaved && runSaved.z > talkSaved.z, saved);

  const b2 = build({ store, session });
  b2.page.open("claunch");
  const back = b2.page.panels.map((w) => `${w.session}:${w.kind}`).sort();
  check("a reload restores the windows", JSON.stringify(back) === '["s1:both","s2:run"]', back);
  const tw = b2.page.panel("s1", "qa");
  check("...with their box", tw && tw.box.w === 500 && tw.box.h === 400, tw && tw.box);
  check("...and scale", tw && Math.abs(tw.scale - 1.1) < 1e-9, tw && tw.scale);
  check("...and draws each one", live(b2.mounts, "both", "s1").length === 1
        && live(b2.mounts, "run", "s2").length === 1,
        b2.mounts.map((m) => [m.kind, m.name, m.live]));
  check("...and keeps their order", Number(b2.page.panel("s2", "run").node.style.zIndex)
        > Number(tw.node.style.zIndex));

  // A window whose tile is not in the preset is not restored.
  const orphan = JSON.parse(store.get("claunch_canvaslayout:/"));
  orphan.projects.claunch.presets[0].panels.push({ session: "s7", kind: "plan", w: 400, h: 300 });
  const store3 = new Map([["claunch_canvaslayout:/", JSON.stringify(orphan)]]);
  const b3 = build({ store: store3 });
  b3.page.open("claunch");
  check("a window of a session with no tile is not restored",
        !b3.page.panels.some((w) => w.session === "s7"), b3.page.panels);
}
{
  // Format 1: the same blob before panels existed is read as it is.
  const v1 = { v: 1, projects: { claunch: { last: "p1", presets: [
    { id: "p1", name: "기본", budget: 5, focus: "s1",
      members: [{ session: "s1", w: 600, h: 400, right: 20, bottom: 20, z: 11, use: 1 }] },
  ] } } };
  const store = new Map([["claunch_canvaslayout:/", JSON.stringify(v1)]]);
  const b = build({ store });
  b.page.open("claunch");
  check("a format-1 preset still opens its tiles", b.page.sessions.includes("s1"), b.page.sessions);
  check("...with no windows", b.page.panels.length === 0, b.page.panels);
  press(b, "s1", "term-wrapupbtn");
  const again = JSON.parse(store.get("claunch_canvaslayout:/"));
  check("the next save writes format 2 with the window",
        again.v === 2 && again.projects.claunch.presets[0].panels.length === 1, again);
}

/* ---- the viewer's per-tile controls (claunch-1ltfz.3, plan c3-view and
   c3-conn, the user's choices of 2026-11-26) -------------------------------
   CLI|HTML switches the tile's body to the session's HTML view in the tile's
   own box (hooks.transcript) and back; the body is saved with the preset; the
   HTML view stops with the page and comes back with it. conn opens the
   page's connection panel about the tile's own channel (hooks.connPanel). */
{
  const views = [];
  const conns = [];
  const store = new Map();
  const spec = {
    transcript: (box, name) => {
      const v = { box, name, live: true };
      views.push(v);
      box.replaceChildren(node("div"));
      return { stop: () => { v.live = false; box.replaceChildren(); } };
    },
    connPanel: (name, link) => conns.push({ name, link }),
  };
  const b = build({ store, spec });
  const { page } = b;
  page.open("claunch");
  page.openTile("s1");
  page.openTile("s2");
  const tile = tileNode(b.nodes["canvas-view"], "s1");
  const root = findAll(tile, "canvas-tile-head")[0].kids[0];
  const radios = findAll(root, "input");
  const choose = (value) => {
    for (const r of radios) r.checked = r.value === value;
    root.fire("change", { target: radios.find((r) => r.value === value) });
  };
  const log = findAll(tile, "canvas-tile-log")[0];
  check("a tile has an HTML view box, hidden on the terminal", !!log && log.hidden === true);
  choose("html");
  const liveViews = () => views.filter((v) => v.live).map((v) => v.name);
  check("CLI|HTML on HTML draws the tile session's HTML view in the tile's box",
        JSON.stringify(liveViews()) === '["s1"]' && views[0].box === log, liveViews());
  check("...shows that box and marks the tile", log.hidden === false && tile.classes.has("canvas-tile-html"));
  check("...and leaves the other tile on its terminal",
        !tileNode(b.nodes["canvas-view"], "s2").classes.has("canvas-tile-html"));
  check("...and the address does not move", b.loc.hash === "#/canvas?project=claunch", b.loc.hash);
  choose("html");
  check("a second change to the same body opens no second view", views.length === 1, views.length);
  const blob = JSON.parse(store.get("claunch_canvaslayout:/"));
  const saved = blob.projects.claunch.presets[0].members;
  check("the preset saves the tile's body",
        saved.find((m) => m.session === "s1").mode === "html"
          && !("mode" in saved.find((m) => m.session === "s2")), saved);
  page.stop();
  check("leaving the canvas stops the HTML view", liveViews().length === 0, liveViews());
  page.open("claunch");
  check("coming back draws it again", JSON.stringify(liveViews()) === '["s1"]', liveViews());
  const b2 = build({ store: new Map(store), spec });
  b2.page.open("claunch");
  check("a reload restores the tile on its HTML view",
        tileNode(b2.nodes["canvas-view"], "s1").classes.has("canvas-tile-html")
          && views.filter((v) => v.live && v.name === "s1").length === 2,
        views.map((v) => [v.name, v.live]));
  choose("cli");
  check("CLI|HTML on CLI stops the view and hides its box",
        views[1].live === false && log.hidden === true && !tile.classes.has("canvas-tile-html"),
        views.map((v) => [v.name, v.live]));
  // conn: the press goes to the page's panel, about this tile's own link.
  const conn = root.kids.find((k) => k.dataset.sh === "term-conn");
  root.fire("click", { target: conn, preventDefault() {} });
  check("conn opens the connection panel about the tile's session",
        conns.length === 1 && conns[0].name === "s1" && typeof conns[0].link === "function", conns);
  check("...reading the tile's channel (none while it is not attached)", conns[0].link() === null);
  check("...and nothing is forwarded", b.forwarded.length === 0, b.forwarded);
  page.closeTile && page.closeTile("s1");
  b2.page.stop();
}

/* ---- modules: one instance per create() ---------------------------------- */
const MODULES = {
  "sim-page.js": "SimPane", "category-page.js": "CategoryPane", "packs-pane.js": "PacksPane",
  "subprocs.js": "SubprocPane", "cli-pane.js": "CliPane", "vm-session-pane.js": "VmSessionPane",
  "wrapup-pane.js": "WrapupPane", "plan-pane.js": "PlanPane", "beads-tree-pane.js": "BeadsTreePane",
  "chat-mode.js": "ChatMode", "talk-pane.js": "TalkPane", "threads-pane.js": "ThreadsPane",
  "qa-pane.js": "QaPane",
};
for (const [file, glob] of Object.entries(MODULES)) {
  const src = read(file);
  const assigned = new RegExp(`globalThis\\.${glob} = (\\w+)\\(\\);`).exec(src);
  check(`${file}: the global is the default instance of a factory`, !!assigned, glob);
  if (!assigned) continue;
  check(`${file}: create() makes a new instance`,
        new RegExp(`globalThis\\.${glob}\\.create = \\(deps\\) => ${assigned[1]}\\(`).test(src));
  check(`${file}: no IIFE left around the module`,
        !new RegExp(`globalThis\\.${glob} = \\(\\(\\) => \\{`).test(src));
}
check("app.js names every module it instantiates",
      Object.values(MODULES).filter((g) => !["TalkPane", "ThreadsPane", "QaPane"].includes(g))
        .every((g) => app.includes(`"${g}"`)),
      Object.values(MODULES).filter((g) => !app.includes(`"${g}"`)));

{
  // The conversation pane: an instance made by create() draws threads and QA
  // panes of its own; the default instance draws the page's.
  const made = [];
  const paneStub = (label) => {
    const one = (id) => ({
      id, mounted: null,
      mount(host, name) { this.mounted = name; host.replaceChildren(node("div")); },
      unmount() { this.mounted = null; },
      focus() {}, select() {}, compose() {}, refresh() {},
    });
    const dflt = one(`${label}:default`);
    dflt.create = () => { const x = one(`${label}:${made.length}`); made.push(x); return x; };
    return dflt;
  };
  const ctx = vm.createContext({
    document: { createElement: (t) => node(t) },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    Number, Math, String, Array, Object,
  });
  ctx.ThreadsPane = paneStub("threads");
  ctx.QaPane = paneStub("qa");
  vm.runInContext(talkSrc, ctx);
  const a = ctx.TalkPane.create();
  const c = ctx.TalkPane.create();
  a.mount(node("div"), "s1", { mode: "both" });
  c.mount(node("div"), "s2", { mode: "threads" });
  ctx.TalkPane.mount(node("div"), "s9", { mode: "threads" });
  check("each created conversation pane holds its own threads pane",
        a.threads() !== c.threads() && a.threads() !== ctx.ThreadsPane
          && a.threads().mounted === "s1" && c.threads().mounted === "s2",
        [a.threads().id, c.threads().id]);
  check("...and its own QA pane", a.qa() !== ctx.QaPane && a.qa().mounted === "s1");
  check("the page's conversation pane still draws the page's threads pane",
        ctx.TalkPane.threads() === ctx.ThreadsPane && ctx.ThreadsPane.mounted === "s9");
  a.unmount();
  check("unmounting one instance leaves the others",
        c.threads().mounted === "s2" && ctx.ThreadsPane.mounted === "s9");
}

/* ---- wiring in app.js ---------------------------------------------------- */
check("app.js hands the canvas its pane hook",
      /pane: \(kind, body, name, opts\) => mountPaneInstance\(/.test(app));
for (const fn of ["openTalkFromRail", "qaNoticeOpen", "wrapupNoticeOpen", "threadNoticeOpen",
                  "planNoticeOpen", "runGateOpenPlan"]) {
  const at = app.indexOf(`function ${fn}(`);
  const body = at >= 0 ? app.slice(at, at + 1500) : "";
  check(`${fn} goes to the canvas first`,
        /typeof canvasShowPane === "function" && canvasShowPane\(/.test(body), fn);
}
// A plan window's handle instance is the pane itself (mountPaneInstance
// answers `{kind, inst}` for a plan), so the item is named through its own
// focus(session, id) -- unlike a conversation window, whose inst hands out
// its panes by name (claunch-8aw16.11). Asking the instance for a `.plan()`
// pane finds nothing and drops the click back onto the session screen.
{
  const at = app.indexOf("function planNoticeOpen(");
  const body = at >= 0 ? app.slice(at, at + 1500) : "";
  check("planNoticeOpen focuses the canvas window's own plan instance",
        /\.inst[\s\S]{0,80}?focus\(session, item\)/.test(body));
}

if (failures) {
  console.log(`${failures} check(s) failed`);
  process.exit(1);
}
assert.ok(true);
console.log("canvaspanel_check: ok");
