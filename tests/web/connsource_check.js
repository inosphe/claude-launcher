/* The connection panel about a canvas tile's channel (claunch-1ltfz.3, plan
   c3-conn — the user chose "타일 단말 기준 (이번 배치)" on 2026-11-26).

   The page has one connection panel (#conn-panel). Its numbers were about
   the session screen's link only; a tile's conn chip now opens the same
   panel about the tile's own channel. What this check holds the page to:

   * the session screen's chip opens and closes the panel exactly as before,
     with the screen's grade and rows, and is drawn open only while the panel
     reads the screen;
   * a tile's press points the panel at that tile: the title names it, the
     grade and the rows are the tile's channel's (channelLinkRows), and the
     screen's chip is not drawn open;
   * the same tile's press closes it, another tile's moves it there, and the
     screen's chip brings it back to the screen without closing it;
   * the copy text says which source it was taken from;
   * every change repaints the tiles' chips at once (CanvasPage.refreshHeaders).

   The real functions are sliced out of app.js; the control socket, the
   screen's own rows and the link log are stubs. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"), "utf8");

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

let failures = 0;
let ran = 0;
function check(what, cond, extra) {
  ran += 1;
  if (cond) { console.log(`ok   ${what}`); return; }
  failures += 1;
  console.log(`FAIL ${what}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function mkel(id) {
  const cls = new Set();
  const n = {
    id, textContent: "", title: "", className: "", attrs: {}, style: {}, kids: [],
    scrollTop: 0, clientHeight: 0, scrollHeight: 0,
    classList: {
      toggle: (c, on) => (on ? cls.add(c) : cls.delete(c)),
      add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
    },
    cls,
    setAttribute(k, v) { n.attrs[k] = String(v); },
    replaceChildren() { n.kids = []; },
    appendChild(c) { n.kids.push(c); return c; },
    append(...cs) { n.kids.push(...cs); },
    querySelector: (sel) => (sel === ".conn-panel-title" ? title : null),
  };
  return n;
}
const title = mkel("title");
title.textContent = "connection";
const ids = ["term-conn", "m-conn", "conn-panel", "conn-panel-grade", "conn-panel-rows",
             "conn-panel-log", "conn-panel-logcount"];
const els = Object.fromEntries(ids.map((id) => [id, mkel(id)]));
els["conn-panel"].cls.add("hidden");

const WS = { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 };
const refresh = [];
const code = [
  "let linkPanelOpen = false;", "let linkPanelPos = null;", "let linkPanelSource = null;",
  "const LINK_PANEL_LOG_LINES = 40;",
  slice("linkPanelAge"), slice("linkPanelReady"),
  slice("channelLinkGrade"), slice("channelLinkRows"),
  slice("linkPanelSourceGrade"), slice("linkPanelSourceRows"),
  slice("linkPanelText"), slice("renderLinkPanel"),
  slice("toggleLinkPanel"), slice("toggleTileLinkPanel"), slice("toggleScreenLinkPanel"),
].join("\n");
const api = new Function(
  "$", "document", "window", "WebSocket", "globalThis", "controlUp",
  `
// The session screen's own reading, by stubs: its grade and rows are not
// what this check measures (linkpanel_browser.cjs drives them), only that
// they are what the screen's source shows.
function linkPanelGrade() { return { grade: "down", why: "screen link reconnecting" }; }
function linkPanelRows() { return [["terminal link", [["session", "screen-s9"]]]]; }
function linkControlRows() { return [["state", "OPEN"]]; }
function linkDaemonRows() { return [["poll verdict", "online"]]; }
function linkLogEntries() { return []; }
function linkLogLine(e) { return String(e); }
` + code + `
return {
  screen: toggleScreenLinkPanel, tile: toggleTileLinkPanel, close: () => toggleLinkPanel(false),
  text: linkPanelText,
  get open() { return linkPanelOpen; }, get source() { return linkPanelSource; },
};`)(
  (id) => els[id] || null,
  { createElement: (tag) => ({ tag, children: [], textContent: "", colSpan: 0,
                               appendChild(c) { this.children.push(c); return c; },
                               append(...c) { this.children.push(...c); } }) },
  { innerHeight: 800, claunchLinkLog: { text: () => "" } },
  WS,
  { CanvasPage: { refreshHeaders: () => refresh.push(1) } },
  () => true,
);

const rowsOf = () => els["conn-panel-rows"].kids
  .map((tr) => tr.children.map((c) => c.children.length ? c.children.map((d) => d.textContent).join("") : c.textContent));
const flat = () => rowsOf().map((r) => r.join("=")).join(" | ");

// The session screen's chip, as before.
api.screen();
check("the screen's chip opens the panel", api.open === true && !els["conn-panel"].cls.has("hidden"));
check("...about the screen's link", /terminal link/.test(flat()) && /screen-s9/.test(flat()), flat());
check("...with the screen's grade", els["conn-panel-grade"].textContent === "down — screen link reconnecting",
      els["conn-panel-grade"].textContent);
check("...the title is the template's word", title.textContent === "connection", title.textContent);
check("...and the screen's chip is drawn open", els["term-conn"].cls.has("open")
      && els["term-conn"].attrs["aria-expanded"] === "true");
api.screen();
check("a second press closes it, as before", api.open === false && els["conn-panel"].cls.has("hidden"));

// A tile's chip: the panel about that tile's channel.
let s1link = { ch: 7, readyState: WS.OPEN, chStartedAt: 0, linkOpenedAt: 0, chLastRx: null };
refresh.length = 0;
api.tile("s1", () => s1link);
check("a tile's chip opens the panel", api.open === true && !els["conn-panel"].cls.has("hidden"));
check("...titled with the tile's session", title.textContent === "connection · s1", title.textContent);
check("...graded by the tile's channel", els["conn-panel-grade"].textContent === "ok",
      els["conn-panel-grade"].textContent);
check("...with the tile channel's rows", /tile channel/.test(flat()) && /session=s1/.test(flat())
      && /via=channel 7/.test(flat()) && /channel=OPEN/.test(flat()) && !/screen-s9/.test(flat()), flat());
check("...and the control socket's and page's rows", /control socket/.test(flat()) && /daemon \/ page/.test(flat()));
check("...the screen's chip is not drawn open", !els["term-conn"].cls.has("open")
      && els["term-conn"].attrs["aria-expanded"] === "false");
check("...the screen's chip keeps the screen's grade", els["term-conn"].cls.has("down"));
check("...the tiles' chips are repainted at once", refresh.length === 1, refresh.length);
check("the copy text names its source", /source: canvas tile s1/.test(api.text(0)), api.text(0));
s1link = null;
api.screen(); api.tile("s1", () => s1link);
check("the panel reads the link when it draws (a dropped channel shows none)",
      /channel=none/.test(flat()) && els["conn-panel-grade"].textContent === "warn — no terminal channel", flat());

// Moving between sources.
api.tile("s2", () => ({ ch: 9, readyState: WS.CLOSED, chStartedAt: 0, linkOpenedAt: null, chLastRx: null }));
check("another tile's chip moves the panel there", api.open && api.source.name === "s2"
      && title.textContent === "connection · s2" && /attached=not yet/.test(flat()), flat());
api.screen();
check("the screen's chip brings it back to the screen without closing it",
      api.open === true && api.source === null && /screen-s9/.test(flat()) && title.textContent === "connection");
api.tile("s2", () => null);
api.tile("s2", () => null);
check("the same tile's chip closes it and forgets the tile", api.open === false && api.source === null);
api.tile("s1", () => null);
api.close();
check("closing (×, Escape) forgets the tile too", api.open === false && api.source === null);

console.log(`connsource_check: ${ran - failures}/${ran}`);
if (failures) process.exit(1);
