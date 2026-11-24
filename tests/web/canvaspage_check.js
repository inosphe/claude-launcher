/* The multi-session canvas (claunch-canvas-implement-lntx1, contract
   `claunch-canvas-view-mode-e6w1s` 4절 1단계): a page of its own at
   `#/canvas?project=<name>`, over one project's sessions.

   What has to hold:
     route      -- the address parses to the page with its project, route()
                   opens and leaves it, and the rail has the way in.
     opening    -- openSession is the one entry point: on the canvas a session
                   becomes a tile, everywhere else it is still the #/s/ route,
                   and the tile head's ⧉ is the way back to the screen. The
                   links that only write an href reach the same place through
                   one delegated listener.
     tiles      -- a tile is a pool member drawn as the session window
                   (`.float-win`, its head with the text-size pill): press
                   raises it and makes it the focused one, ⤢ fills the board,
                   × takes it away, and the state word is the rail's.
     screens    -- a tile that is not attached shows its session's last
                   screen, read from the daemon's capture through one
                   `POST /api/batch` per tick, painted into the tile, never
                   read twice inside the per-tile floor, and batched rather
                   than multiplied past the daemon's own cap (contract 2.7 ·
                   4절 3b). The request leaves through the `api` the page was
                   created with (`CanvasPage.create({api})`), which is where
                   app.js's connection budget and 401 re-login live; a read
                   that went around it is a failure here, and a page created
                   with no api reads nothing.
     budget     -- the preset's N decides how many tiles hold a slot, and the
                   one that loses it says so and gets it back on a press.
     presets    -- two presets keep their own members and boxes, one save does
                   not touch the other, the selection is per tab while the
                   last used one is the default for a new one, and a reload
                   restores boxes and focus.
     surface    -- leaving the page hands the pool back; nothing keeps working
                   for a surface nobody is looking at.
     wiring     -- the markup carries the view, the nav entry and the module,
                   the stylesheet carries the page, and the module is
                   registered in test_web_topology's CHECKS. */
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
const css = read("style.css");
const html = read("index.html");
const topology = fs.readFileSync(path.join(__dirname, "..", "test_web_topology.py"), "utf8");

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function sliceFn(name, src = app) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  let depth = 0;
  for (let i = src.indexOf("{", start); i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}" && !--depth) return src.slice(start, i + 1);
  }
  throw new Error("unbalanced " + name);
}

/* ---- stub DOM ---------------------------------------------------------- */
const BOARD_BOX = { width: 1000, height: 700, top: 0, left: 0, right: 1000, bottom: 700 };

function node(tag) {
  const n = {
    tag, kids: [], text: "", classes: new Set(), handlers: {}, attrs: {},
    dataset: {}, parentNode: null, hidden: false, value: "", title: "",
    style: { zIndex: "", width: "", height: "", right: "", bottom: "" },
    getBoundingClientRect: () => BOARD_BOX,
    setAttribute(k, v) { n.attrs[k] = String(v); },
    getAttribute(k) { return k in n.attrs ? n.attrs[k] : null; },
    removeAttribute(k) { delete n.attrs[k]; },
    appendChild(c) { c.parentNode = n; n.kids.push(c); return c; },
    append(...cs) { for (const c of cs) n.appendChild(c); },
    replaceChildren(...cs) { n.kids = []; for (const c of cs) n.appendChild(c); },
    removeChild(c) { n.kids = n.kids.filter((k) => k !== c); c.parentNode = null; return c; },
    addEventListener(k, fn) { (n.handlers[k] ||= []).push(fn); },
    removeEventListener(k, fn) {
      n.handlers[k] = (n.handlers[k] || []).filter((f) => f !== fn);
    },
    fire(k, ev) { (n.handlers[k] || []).forEach((fn) => fn(ev || {})); },
    querySelector(sel) {
      // `:scope > .x` is a direct child, which paintWinPause asks for.
      if (sel.startsWith(":scope > ")) {
        return n.kids.find((k) => matches(k, sel.slice(":scope > ".length))) || null;
      }
      return findAll(n, sel)[0] || null;
    },
    querySelectorAll(sel) { return findAll(n, sel); },
    closest(sel) { return matches(n, sel) ? n : null; },
  };
  n.classList = {
    add: (...c) => c.forEach((x) => n.classes.add(x)),
    remove: (...c) => c.forEach((x) => n.classes.delete(x)),
    toggle: (c, on) => (on ? n.classes.add(c) : n.classes.delete(c)),
    contains: (c) => n.classes.has(c),
  };
  Object.defineProperty(n, "children", { get: () => n.kids });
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

function matches(n, sel) {
  if (!sel) return false;
  if (sel.startsWith(".")) return n.classes.has(sel.slice(1));
  if (sel.startsWith("a[href^=")) {
    return n.tag === "a" && String(n.attrs.href || "").startsWith(
      sel.slice('a[href^="'.length, -2));
  }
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

/* ---- a sandbox --------------------------------------------------------- */
function build(o = {}) {
  const store = o.store || new Map();
  const session = o.session || new Map();
  const storage = (map) => ({
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
  });
  const nodes = {};
  for (const id of ["canvas-view"]) nodes[id] = node("div");
  const clicks = [];
  const loc = { hash: o.hash || "" };
  // Time is the test's: a tile's screen read is due or not according to a
  // floor, and a floor cannot be held still with the wall clock.
  const clock = o.clock || { t: 1700000000000 };
  // The reads the page makes. A canvas tile reads its session's screen through
  // `POST /api/batch` (contract 2.7), so what is recorded here is the request
  // as it leaves the page.
  const fetches = [];
  const answers = o.answers || {};
  const fetchStub = async (target, init) => {
    const body = JSON.parse((init && init.body) || "{}");
    const requested = Array.isArray(body.paths) ? body.paths : [];
    fetches.push({
      url: String(target),
      method: (init && init.method) || "GET",
      paths: requested,
    });
    const reply = {};
    for (const p of requested) {
      const name = decodeURIComponent(String(p).split("/")[3] || "");
      reply[p] = Object.prototype.hasOwnProperty.call(answers, name)
        ? answers[name]
        : { lines: [`${name} painted one`, `${name} painted two`], status: "running" };
    }
    // `POST /api/batch` answers an envelope: `{errors, statuses, answers}`,
    // each read under its own path inside `answers` (`_with_answers` in
    // daemon/api.py, and app.js reads `body.answers`). The stub answers that
    // shape — a flat map here would let a client reading the wrong layer pass
    // (`flat: true` builds exactly that, so a check can prove the difference).
    const payload = o.flat ? reply : { answers: reply, errors: {}, statuses: {} };
    return { ok: true, status: 200, json: async () => payload };
  };
  // app.js hands the page its request layer at load (`CanvasPage.create`), and
  // this harness plays app.js. The stub `api` is the ONE way a capture read
  // may leave the page; `bypassed` records a request that went around it, so a
  // `readSlice` reverted to a fetch of its own fails a check instead of hiding
  // behind the same reply (`claunch-canvas-implement-lntx1.2`).
  const bypassed = [];
  const warns = [];
  const apiStub = (path, opts) => fetchStub("/" + String(path).replace(/^\//, ""), opts);
  const rawFetch = async (target, init) => {
    bypassed.push({ url: String(target), method: (init && init.method) || "GET" });
    return fetchStub(target, init);
  };
  const consoleStub = { log: () => {}, warn: (m) => warns.push(String(m)), error: () => {} };
  const doc = {
    hidden: !!o.hidden,
    createElement: (tag) => node(tag),
    getElementById: (id) => nodes[id] || null,
    addEventListener: (k, fn) => {
      if (k === "click") clicks.push(fn);
    },
  };
  const ctx = vm.createContext({
    document: doc,
    location: loc,
    localStorage: storage(store),
    sessionStorage: storage(session),
    console: consoleStub,
    Math, Date: { now: () => clock.t }, JSON, Number, String, Array, Object, Set, Map, Boolean,
    fetch: rawFetch,
    setTimeout: (fn) => { fn(); return 0; },
    clearTimeout: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    sessionsCache: o.sessions || [
      { name: "s1", status: "running", project: "claunch" },
      { name: "s2", status: "running", project: "claunch" },
      { name: "s3", status: "exited", exit_code: 3, project: "claunch" },
      { name: "s9", status: "running", project: "other" },
    ],
    railMetaText: (s) => (s && s.status === "exited" ? `exit ${s.exit_code}` : ""),
    BASE: "/",
  });
  vm.runInContext(poolSrc, ctx);
  vm.runInContext(frameSrc, ctx);
  vm.runInContext(canvasSrc, ctx);
  // What app.js does at its own load. `noApi` builds the other side: a page
  // that was never handed a request layer.
  // The pause badge is app.js's own `paintWinPause`, the one the session
  // window wears, sliced in with what it reads.
  vm.runInContext("const WIN_PAUSE_TEXT = FloatPool.PAUSE_TEXT;\n" +
    "function floatWinKeyOf() { return null; }\nfunction resumeFloatWin() {}\n" +
    [sliceFn("el"), sliceFn("winSelector"), sliceFn("paintWinPause")].join("\n") +
    "\nglobalThis.paintWinPause = paintWinPause;", ctx);
  if (!o.noApi) {
    ctx.CanvasPage.create({
      api: apiStub,
      pause: (n, on, onPress) => ctx.paintWinPause(n, on, onPress),
    });
  }
  // The one entry point the whole page now goes through, plus its listener.
  vm.runInContext(sliceFn("openSession") + "\n" + sliceFn("bindSessionLinkClicks"), ctx);
  vm.runInContext("bindSessionLinkClicks();", ctx);
  return {
    ctx, page: ctx.CanvasPage, nodes, store, session, loc, clicks, fetches, bypassed,
    warns, clock,
  };
}

/* ---- route ------------------------------------------------------------- */
{
  const parseHash = sliceFn("parseHash");
  const ctx = vm.createContext({
    URLSearchParams,
    location: { hash: "" },
  });
  vm.runInContext(
    `function hashQuery(h) {
       const s = h || "";
       const q = s.indexOf("?");
       return new URLSearchParams(q < 0 ? "" : s.slice(q + 1));
     }` + parseHash, ctx);
  const withProject = ctx.parseHash("#/canvas?project=claunch");
  check("the address names the page and its project",
        withProject.page === "canvas" && withProject.project === "claunch", withProject);
  const bare = ctx.parseHash("#/canvas");
  check("a canvas with no project shows every session",
        bare.page === "canvas" && bare.project === "", bare);
}

check("route() opens the canvas with the address's project",
      /case "canvas": showView\("canvas"\); globalThis\.CanvasPage\.open\(r\.project\); break;/
        .test(app), true);
check("route() hands the surface back when the page is left",
      /if \(r\.page !== "canvas"\) globalThis\.CanvasPage\?\.stop\(\);/.test(app), true);
check("the canvas is a page the router knows",
      /canvas: "canvas-view",/.test(app), true);
check("the dashboard's poll repaints the canvas it already feeds",
      /if \(globalThis\.CanvasPage\) globalThis\.CanvasPage\.refresh\(\);/.test(app), true);
check("app.js hands the canvas its request layer at load",
      /if \(globalThis\.CanvasPage\) globalThis\.CanvasPage\.create\(\{\s*\n\s*api,/
        .test(app), true);

/* ---- opening a session -------------------------------------------------- */
{
  const { ctx, page, loc } = build();
  page.open("claunch");
  check("the page reports its project", page.project === "claunch", page.project);

  ctx.openSession("s1");
  check("on the canvas a session becomes a tile, not a page",
        page.sessions.includes("s1") && loc.hash === "", { tiles: page.sessions, hash: loc.hash });
  check("...and it is the focused tile", page.focused === "s1", page.focused);

  // The same session again focuses the tile it already has.
  ctx.openSession("s1");
  check("opening a session twice does not make two tiles",
        page.sessions.filter((n) => n === "s1").length === 1, page.sessions);

  loc.hash = "";
  page.stop();
  ctx.openSession("s2");
  check("off the canvas the same call is the #/s/ route it always was",
        loc.hash === "#/s/s2" && !page.sessions.includes("s2"), { hash: loc.hash, tiles: page.sessions });

  page.open("claunch");
  loc.hash = "";
  ctx.openSession("s3", { screen: true });
  check("opts.screen is the tile head's way out, even on the canvas",
        loc.hash === "#/s/s3", loc.hash);

  // ⧉ on the tile head
  loc.hash = "";
  const tile = page.sessions.includes("s1") ? "s1" : page.sessions[0];
  const view = ctx.document.getElementById("canvas-view");
  const _b = view.kids[1];
  const tileNode = findAll(view, "canvas-tile").find((n) => n.dataset.session === tile);
  const openBtn = findAll(tileNode, "canvas-tile-screen")[0];
  openBtn.fire("click", { stopPropagation() {} });
  check("the tile head's ⧉ opens that session on the session screen",
        loc.hash === "#/s/" + tile, { hash: loc.hash, tile });
}

/* ---- the delegated link listener --------------------------------------- */
{
  const built = build();
  const { ctx, page, loc, clicks } = built;
  const anchor = node("a");
  anchor.attrs.href = "#/s/s2";

  // off the canvas the listener does nothing at all
  page.stop();
  loc.hash = "";
  const outside = { target: anchor, button: 0, preventDefault() { this.hit = true; } };
  clicks.forEach((fn) => fn(outside));
  check("a session link off the canvas is the browser's own navigation",
        !outside.hit && loc.hash === "", { hit: !!outside.hit, hash: loc.hash });

  page.open("claunch");
  loc.hash = "";
  const inside = { target: anchor, button: 0, preventDefault() { this.hit = true; } };
  clicks.forEach((fn) => fn(inside));
  check("on the canvas a session link opens a tile instead",
        page.sessions.includes("s2") && loc.hash === "", { tiles: page.sessions, hash: loc.hash });
  check("...and the browser's own navigation is suppressed", !!inside.hit, inside.hit);

  // a new-tab press is the reader asking for a tab of its own
  page.closeTile("s2");
  loc.hash = "";
  const meta = { target: anchor, button: 0, metaKey: true, preventDefault() { this.hit = true; } };
  clicks.forEach((fn) => fn(meta));
  check("a modified press keeps the browser's new-tab behaviour",
        !meta.hit && !page.sessions.includes("s2"), { hit: !!meta.hit, tiles: page.sessions });
}

/* ---- tiles ------------------------------------------------------------- */
{
  const { ctx, page } = build();
  page.open("claunch");
  const view = ctx.document.getElementById("canvas-view");
  page.openTile("s1");
  page.openTile("s2");

  const tiles = findAll(view, "canvas-tile");
  check("two tiles are on the board", tiles.length === 2, tiles.length);
  // A tile is the session window's markup (index.html `#term-session`): the
  // `.float-win` frame, its head with the title and the control group, the
  // body and the grip.
  check("each tile is a session window with the session's name on its head",
        tiles.every((t) => t.classes.has("float-win") &&
                            findAll(t, "float-win-head").length === 1 &&
                            findAll(t, "float-win-body").length === 1 &&
                            findAll(t, "split-frame-grip").length === 1 &&
                            t.dataset.session === findAll(t, "split-frame-title")[0].text),
        tiles.map((t) => [t.dataset.session, [...t.classes]]));
  check("...with nothing under the body taking the grid's height",
        tiles.every((t) => findAll(t, "canvas-tile-state").length === 0),
        tiles.map((t) => findAll(t, "canvas-tile-state").length));
  check("...and the text-size pill in its head",
        tiles.every((t) => findAll(findAll(t, "float-win-head")[0], "term-zoom").length === 1),
        tiles.map((t) => t.dataset.session));
  // The state word is the rail's: railMetaText's answer when it has one
  // (an exited record's `exit 3`), the bare status when it does not. It is
  // on the window's title, as `${session} — ${word}`.
  page.openTile("s3");
  const words = findAll(view, "canvas-tile").map(
    (t) => [t.dataset.session,
      findAll(t, "split-frame-title")[0].title.split(" — ").slice(1).join(" — ")]);
  check("a running tile says so and an ended one says how it ended",
        words.find(([s]) => s === "s1")[1] === "running" &&
        words.find(([s]) => s === "s3")[1] === "exit 3", words);
  page.closeTile("s3");
  tiles.length = 0;
  tiles.push(...findAll(view, "canvas-tile"));

  // a press raises and focuses
  const second = tiles.find((t) => t.dataset.session === "s2");
  second.fire("pointerdown", { button: 0, clientX: 0, clientY: 0, target: second });
  check("a press makes that tile the focused one", page.focused === "s2", page.focused);
  check("...and paints it in front",
        Number(second.style.zIndex) > Number(tiles.find((t) => t.dataset.session === "s1").style.zIndex),
        tiles.map((t) => [t.dataset.session, t.style.zIndex]));

  // × takes it away
  const shut = findAll(second, "split-frame-close")[0];
  shut.fire("click", {});
  check("× takes the tile off the canvas, not the session off the daemon",
        !page.sessions.includes("s2") && page.sessions.includes("s1"), page.sessions);

  // ⤢ fills the board
  const one = findAll(view, "canvas-tile").find((t) => t.dataset.session === "s1");
  findAll(one, "split-frame-max")[0].fire("click", {});
  check("⤢ fills the board",
        one.style.width === `${BOARD_BOX.width - 24}px` &&
        one.style.height === `${BOARD_BOX.height - 24}px`,
        { w: one.style.width, h: one.style.height });
  findAll(one, "split-frame-max")[0].fire("click", {});
  check("...and puts it back where it was",
        one.style.width !== `${BOARD_BOX.width - 24}px`, one.style.width);
}

/* ---- the z band (claunch-canvas-implement-lntx1.1) ---------------------- */
/* `renumber()` runs when the band fills up and re-lays every tile from
   Z_MIN up. It sorts by the pool's `rankOf` hook — where each tile paints
   now. Without that hook every rank is 0, the sort keeps the registry's
   order instead of the painted one, and the tiles behind the pressed one can
   swap: the reproduction is a tile pressed above a tile registered after it. */
{
  const { ctx, page } = build();
  page.open("claunch");
  const view = ctx.document.getElementById("canvas-view");
  page.openTile("s1");
  page.openTile("s2");
  page.openTile("s3");
  const at = () => findAll(view, "canvas-tile")
    .map((t) => [t.dataset.session, Number(t.style.zIndex)]);
  const press = (session, node) =>
    node.fire("pointerdown", { button: 0, clientX: 0, clientY: 0, target: node });

  // s2 is registered before s3 and is pressed above it: painted order and
  // registry order disagree from here on.
  const tiles = () => findAll(view, "canvas-tile");
  press("s2", tiles().find((t) => t.dataset.session === "s2"));
  const before = Object.fromEntries(at());
  check("a pressed tile paints above the one registered after it",
        before.s2 > before.s3, at());

  // Press s1 until the band fills and renumber() runs, the way a reader
  // raises a tile with repeated presses.
  const s1 = tiles().find((t) => t.dataset.session === "s1");
  for (let i = 0; i < 30; i++) press("s1", s1);
  const after = Object.fromEntries(at());
  check("a renumber at the top of the band keeps the background tiles' order",
        (before.s2 > before.s3) === (after.s2 > after.s3),
        { before, after });
  check("...and the pressed tile is still in front",
        after.s1 > Math.max(after.s2, after.s3), { before, after });
}

/* ---- budget ------------------------------------------------------------ */
{
  const { ctx, page } = build();
  page.open("claunch");
  const view = ctx.document.getElementById("canvas-view");
  page.openTile("s1");
  // The budget is the head's number; setting it is the same path a reader's
  // change takes.
  const budgetBox = findAll(view, "input")[0];
  budgetBox.value = "1";
  page.openTile("s2");
  const tiles = findAll(view, "canvas-tile");
  const suspended = tiles.filter((t) => t.classes.has("win-suspended"));
  check("a tile beyond the preset's budget gives up its slot",
        tiles.length === 2 && suspended.length === 1, tiles.map((t) => [t.dataset.session, [...t.classes]]));
  // The session window's own badge, on the tile (contract 2.1): the words are
  // FloatPool.PAUSE_TEXT's, so a reader meets the same sentence on both
  // surfaces. The state line keeps saying what the SESSION is, which is why
  // the two are checked apart. It sits on the window's body, under the
  // tile's header bar and window head (claunch-canvas-implement-lntx1.3.1.1).
  check("...and wears the paused badge the floating window wears",
        findAll(suspended[0], "float-win-body")[0].kids.filter((k) => k.classes.has("win-pause")).length === 1 &&
        findAll(suspended[0], "win-pause-text")[0].text === ctx.FloatPool.PAUSE_TEXT,
        findAll(suspended[0], "win-pause").length);
  check("...while its title still says what the session is",
        !findAll(suspended[0], "split-frame-title")[0].title.includes("예산 밖"),
        findAll(suspended[0], "split-frame-title")[0].title);

  // a press brings it back, and the other one gives the slot up
  suspended[0].fire("pointerdown", { button: 0, clientX: 0, clientY: 0, target: suspended[0] });
  const after = findAll(view, "canvas-tile");
  check("a press takes the slot back",
        !after.find((t) => t.dataset.session === suspended[0].dataset.session).classes.has("win-suspended"),
        after.map((t) => [t.dataset.session, [...t.classes]]));
  check("...and the least recently used tile is the one that gave it up",
        after.filter((t) => t.classes.has("win-suspended")).length === 1,
        after.map((t) => [t.dataset.session, [...t.classes]]));
}

/* ---- presets ----------------------------------------------------------- */
{
  const built = build();
  const { ctx, page } = built;
  const view = ctx.document.getElementById("canvas-view");
  page.open("claunch");
  page.openTile("s1");
  const first = page.preset;
  check("a canvas starts with one preset", page.presets().length === 1, page.presets());

  // ＋ makes a second, empty preset
  const plus = findAll(view, "canvas-btn").find((b) => b.text === "＋");
  plus.fire("click", {});
  check("＋ opens a second preset", page.presets().length === 2, page.presets());
  check("...and it starts empty", page.sessions.length === 0, page.sessions);
  check("...taking the reader with it", page.preset !== first, page.preset);

  page.openTile("s2");
  page.openTile("s3");
  check("the second preset holds its own members",
        page.sessions.sort().join(",") === "s2,s3", page.sessions);

  // back to the first: its own members, untouched by the second's saves
  const pick = findAll(view, "select")[0];
  pick.value = page.presets()[0].id;
  pick.fire("change", {});
  check("switching back restores the first preset's members",
        page.sessions.join(",") === "s1", page.sessions);
  check("...without the second preset's saves having reached it",
        page.presets()[0].members === 1 && page.presets()[1].members === 2,
        page.presets());

  // The last preset cannot be deleted; the other one can.
  //
  // The board right now shows the first preset (s1), and the one about to go
  // is that first preset: `switchTo()` saves `presetId` on its way out, and
  // `presetId` still names the deleted one. So this is the case where a save
  // can reach the survivor and overwrite its members with the deleted
  // canvas's tiles — the survivor has to come out holding what it held.
  const del = findAll(view, "canvas-btn").find((b) => b.text === "삭제");
  const doomedId = page.presetId;
  const survivor = page.presets().find((p) => p.id !== doomedId);
  check("the preset being deleted is the one on the board",
        page.presets().find((p) => p.id === doomedId).sessions.join(",") === "s1",
        page.presets());
  del.fire("click", {});
  check("a preset can be deleted while another remains", page.presets().length === 1, page.presets());
  check("deleting the preset on the board leaves the survivor's own members",
        page.presets()[0].sessions.join(",") === survivor.sessions.join(","),
        { before: survivor.sessions, after: page.presets()[0].sessions });
  check("...and the board draws the survivor, not the deleted canvas",
        page.sessions.sort().join(",") === survivor.sessions.slice().sort().join(","),
        { board: page.sessions, survivor: survivor.sessions });
  del.fire("click", {});
  check("the last preset cannot be deleted", page.presets().length === 1, page.presets());

  // A reload: same storage, a fresh page.
  const again = build({ store: built.store, session: built.session });
  again.page.open("claunch");
  check("a reload restores the same preset", again.page.preset === page.preset,
        { before: page.preset, after: again.page.preset });
  check("...and its members", again.page.sessions.sort().join(",") === page.sessions.sort().join(","),
        { before: page.sessions, after: again.page.sessions });
  const reloaded = findAll(again.ctx.document.getElementById("canvas-view"), "canvas-tile");
  check("...in the boxes they were left in",
        reloaded.length === page.sessions.length &&
        reloaded.every((t) => t.style.width && t.style.right !== ""),
        reloaded.map((t) => [t.style.width, t.style.right, t.style.bottom]));
}

/* ---- surface ----------------------------------------------------------- */
{
  const { ctx, page } = build();
  const view = ctx.document.getElementById("canvas-view");
  const badges = () => findAll(view, "canvas-tile")
    .filter((t) => t.classes.has("win-suspended")).length;
  // A floating pane on the session screen, standing in for the windows the
  // pool there owns. It is registered before the canvas opens, so everything
  // the canvas does from here on can be read against it.
  const winNode = ctx.document.createElement("div");
  ctx.FloatPool.register("win1", { node: winNode, session: "s1" });
  page.open("claunch");
  page.openTile("s1");
  page.openTile("s2");
  page.openTile("s3");
  check("the canvas is the surface on screen", page.covers() === true, page.covers());
  // 2.1: one pool per surface. The tile named `s1` is on this board, and the
  // session screen's pool does not know it.
  const shared = ctx.FloatPool.member("s1");
  check("a tile joins the canvas's own pool, not the session screen's",
        shared === null && ctx.FloatPool.keys().join(",") === "win1",
        { sessionPool: ctx.FloatPool.keys(), tile: shared === null ? "absent" : "present" });

  page.stop();
  check("leaving the page hands it back", page.covers() === false, page.covers());
  check("...without moving the session screen's surface",
        ctx.FloatPool.isActive() === true, ctx.FloatPool.isActive());

  // Off screen, the canvas's pool counts none of its tiles: three tiles and a
  // budget of one suspends nobody, because the surface is not active.
  const box = findAll(view, "canvas-budget")[0];
  box.value = "1";
  box.fire("change");
  check("the pool counts none of its tiles while it is off screen", badges() === 0,
        findAll(view, "canvas-tile").map((t) => [t.dataset.session, [...t.classes]]));

  // Back on screen the same budget does bite — the positive half of the check
  // above, so a pool that never suspends anything cannot pass it.
  page.open("claunch");
  check("...and counts them again when it is back on screen",
        page.sessions.length === 3 && badges() === 2,
        findAll(view, "canvas-tile").map((t) => [t.dataset.session, [...t.classes]]));
  check("the canvas's own budget never reaches the session screen's window",
        ctx.FloatPool.isSuspended("win1") === false
          && ctx.FloatPool.openKeys().join(",") === "win1",
        { suspended: ctx.FloatPool.isSuspended("win1"), open: ctx.FloatPool.openKeys() });
  check("nothing repaints for a surface nobody sees",
        (page.stop(), page.refresh(), page.covers() === false), page.covers());
}

/* ---- wiring ------------------------------------------------------------ */
check("the rail has the way in",
      /<a href="#\/canvas" data-page="canvas">/.test(html), true);
check("the page has its container", /<div id="canvas-view" class="hidden"><\/div>/.test(html), true);
check("the module loads before app.js, after term-view.js",
      html.indexOf('src="static/canvas-page.js"') > html.indexOf('src="static/term-view.js"') &&
      html.indexOf('src="static/canvas-page.js"') < html.indexOf('src="static/app.js"'), true);
check("the stylesheet carries the page and its tiles",
      /#canvas-view \{/.test(css) && /\.canvas-tile\.focused \{/.test(css) && /\.canvas-board \{/.test(css), true);
check("the harness is registered where they all are",
      topology.includes('"canvaspage_check.js"'), true);

/* ---- the screen of a stopped tile (contract 2.7 · 4절 3b) ---------------
   A tile that is not attached shows its session's last screen, read from the
   daemon's capture through `POST /api/batch`. Three things have to hold, and
   the third is why this section runs on promises while the rest of the file
   runs on the spot: the request leaves the page in one batch, the answer is
   painted a microtask later, and the per-tile floor keeps a tile from asking
   on every dashboard tick. */
const settle = async (n = 8) => {
  for (let i = 0; i < n; i += 1) await Promise.resolve();
};

async function checkScreens() {
  const clock = { t: 1700000000000 };
  const built = build({ clock });
  const { ctx, page, fetches, bypassed } = built;
  page.open("claunch");
  const view = ctx.document.getElementById("canvas-view");
  const tileOf = (name) => findAll(view, "canvas-tile").find((t) => t.dataset.session === name);
  page.openTile("s1");
  page.openTile("s3");
  fetches.length = 0;

  page.refresh();
  await settle();
  check("the dashboard's tick asks for the tiles' screens",
        fetches.length === 1 && fetches[0].method === "POST" && fetches[0].url === "/api/batch",
        fetches);
  check("...one capture path per tile",
        (fetches[0] || { paths: [] }).paths.join(",") ===
          "/api/sessions/s1/capture?format=json,/api/sessions/s3/capture?format=json",
        (fetches[0] || { paths: [] }).paths);
  check("the read goes through the page's api, not a fetch of its own",
        bypassed.length === 0 && fetches.length === 1, bypassed);

  const painted = tileOf("s1") && findAll(tileOf("s1"), "canvas-tile-capture")[0];
  check("the answer is painted into the tile",
        !!painted && painted.hidden === false &&
        /s1 painted one/.test(painted.textContent) && /s1 painted two/.test(painted.textContent),
        painted && [painted.hidden, painted.textContent]);
  check("...and the state word stays on the window's title",
        /running/.test(findAll(tileOf("s1"), "split-frame-title")[0].title),
        findAll(tileOf("s1"), "split-frame-title")[0].title);

  // The floor: a second tick inside it costs nothing.
  clock.t += 1000;
  page.refresh();
  await settle();
  check("a tile inside the floor is not read again", fetches.length === 1, fetches.length);
  clock.t += 4000;
  page.refresh();
  await settle();
  check("...and one past the floor is", fetches.length === 2, fetches.length);

  // A session the daemon does not list has no screen to ask for.
  page.openTile("ghost");
  clock.t += 5000;
  page.refresh();
  await settle();
  const asked = (fetches[fetches.length - 1] || { paths: [] }).paths.join(",");
  check("a tile naming a session this daemon does not list is not read",
        !/ghost/.test(asked) && /s1/.test(asked), asked);
  check("...and it keeps its state word alone",
        findAll(tileOf("ghost"), "canvas-tile-capture")[0].hidden === true,
        findAll(tileOf("ghost"), "canvas-tile-capture")[0].hidden);

  // An empty answer is not a blank screen either.
  const quiet = build({ clock: { t: 1700000000000 }, answers: { s1: { lines: [] } } });
  quiet.page.open("claunch");
  quiet.page.openTile("s1");
  quiet.page.refresh();
  await settle();
  check("an answer with no lines leaves the state word showing",
        findAll(findAll(quiet.ctx.document.getElementById("canvas-view"), "canvas-tile")[0],
                 "canvas-tile-capture")[0].hidden === true, true);

  // The reply is an envelope, and this is the check that says so: the same
  // answers handed over as a flat map must paint nothing, because the page
  // reads `answers` and only `answers` (`_with_answers` in daemon/api.py).
  // Without this, a stub that answered flat would pass while the real route
  // painted every tile blank — the shape of the route is part of the contract.
  const flat = build({ clock: { t: 1700000000000 }, flat: true });
  flat.page.open("claunch");
  flat.page.openTile("s1");
  flat.page.refresh();
  await settle();
  check("a body that is not the batch envelope paints no screen",
        findAll(findAll(flat.ctx.document.getElementById("canvas-view"), "canvas-tile")[0],
                 "canvas-tile-capture")[0].hidden === true,
        findAll(findAll(flat.ctx.document.getElementById("canvas-view"), "canvas-tile")[0],
                 "canvas-tile-capture")[0].textContent);

  // A page app.js never handed a request layer reads nothing at all. The
  // alternative would be a fetch of its own, which is the path this stage
  // closed; saying so once is how a reader finds out why the tiles are bare.
  const bare = build({ clock: { t: 1700000000000 }, noApi: true });
  bare.page.open("claunch");
  bare.page.openTile("s1");
  bare.fetches.length = 0;
  bare.page.refresh();
  await settle();
  check("a page created with no api reads no screens",
        bare.fetches.length === 0 && bare.bypassed.length === 0,
        { fetches: bare.fetches.length, bypassed: bare.bypassed.length });
  check("...and says so, once",
        bare.warns.length === 1 && /api\(\)/.test(bare.warns[0]), bare.warns);
  bare.page.refresh();
  await settle();
  check("...still one line on the next tick", bare.warns.length === 1, bare.warns.length);

  // A canvas holding more tiles than its budget reads only the ones with a
  // slot (contract 2.1: a tile over the budget asks the daemon nothing), and
  // the ones it does read go out as ONE request inside the daemon's cap.
  const many = build({
    clock: { t: 1700000000000 },
    sessions: Array.from({ length: 30 }, (_, i) => ({
      name: `t${i + 1}`, status: "running", project: "claunch",
    })),
  });
  many.page.open("claunch");
  for (let i = 1; i <= 30; i += 1) many.page.openTile(`t${i}`);
  many.fetches.length = 0;
  many.page.refresh();
  await settle(40);
  const sizes = many.fetches.map((f) => f.paths.length);
  check("a canvas past its budget reads only the tiles holding a slot",
        sizes.reduce((a, b) => a + b, 0) === many.page.budget,
        { budget: many.page.budget, sizes });
  check("...and those go out in one request, inside the daemon's cap",
        many.fetches.length === 1 && sizes.every((n) => n <= 24), sizes);
  // The waste this closes: a tile over the budget used to be asked for on
  // every tick, so a 30-tile canvas spent 30 reads a tick for 5 pictures.
  many.fetches.length = 0;
  many.clock.t += 5000;
  many.page.refresh();
  await settle(40);
  check("a tile over the budget is not read on the next tick either",
        many.fetches.every((f) => f.paths.length <= many.page.budget),
        many.fetches.map((f) => f.paths.length));

  // A tab nobody is looking at reads nothing.
  const away = build({ clock: { t: 1700000000000 }, hidden: true });
  away.page.open("claunch");
  away.page.openTile("s1");
  away.fetches.length = 0;
  away.page.refresh();
  await settle();
  check("a hidden tab reads no screens", away.fetches.length === 0, away.fetches.length);
}

/* The cap the canvas writes down is the daemon's own, not a second ceiling. */
{
  const apiPy = fs.readFileSync(path.join(STATIC, "../../daemon/api.py"), "utf8");
  const apiCap = Number((apiPy.match(/^BATCH_MAX = (\d+)/m) || [])[1]);
  const pageCap = Number((app.match(/^const BATCH_MAX = (\d+);/m) || [])[1]);
  const canvasCap = Number((canvasSrc.match(/^  const SCREEN_BATCH_MAX = (\d+);/m) || [])[1]);
  check("the canvas's per-request cap is the daemon's own",
        canvasCap > 0 && canvasCap === apiCap && canvasCap === pageCap,
        { canvasCap, apiCap, pageCap });
  check("the canvas holds a per-tile read floor",
        /const SCREEN_EVERY_MS = \d+;/.test(canvasSrc), true);
}

checkScreens().then(() => {
  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("canvaspage_check: all checks passed");
}).catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
