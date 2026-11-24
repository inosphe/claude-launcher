/* The attention path panel against the real dashboard (claunch-5cijd.19).

   Serves the shipped static/index.html (app.js, attnpanel.js,
   ctxsum/path.js, ctxsum/path.css) against a fixture of the reads the
   picture makes and a control socket of its own (/api/control/ws, a minimal
   WebSocket server here) that can push the daemon's "ledger" frame, refuse
   upgrades (the socket down) and accept them again. Measured:
     1. #/context opens the panel and the address goes back to the page it
        came from; the panel appears (attn-panel-appear) and draws in the
        dashboard's document, no iframe;
     2. the panel stays open across pages, and after a reload it comes back
        where it was moved to (localStorage), the picture drawn again;
     3. a "ledger" frame on the control socket re-reads only the parts it
        names (events -> events + timeline; no edges, no stats), the new
        node appears marked (ap-enter, ap-changed) and the rows that moved
        slide (FLIP); a frame with the same seq again reads nothing;
     4. the socket down: the panel says it polls and reads everything every
        pollMs; the socket back: it reads once, then no more polls; a socket
        whose init does not say "ledger": true (a daemon from before this
        change) is polled while it is up;
     5. prefers-reduced-motion: nothing slides or fades, the changed mark is
        static;
     6. maximize covers the window less its margin, minimize leaves the head,
        close hides it and the next load keeps it closed;
     7. the dashboard's rules do not reach the picture (#ap-notice and the
        dashboard's #notice are different elements, the picture's buttons
        take path.css's font size). */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml" };
const NOW = Math.floor(Date.now() / 1000);

let id = 0;
const ev = (at, kind, session, extra = {}) => ({ id: ++id, at, kind, session, pane: "", ref: `s:${session}`, refs: [], src: "dashboard", ...extra });
const EVENTS = [
  ev(NOW - 1500, "session.open", "a"),
  ev(NOW - 1200, "session.open", "b", { refs: ["parent:a"] }),
  ev(NOW - 900, "session.open", "a"),
  ev(NOW - 600, "session.open", "c", { refs: ["parent:a"] }),
];
const EDGES = [{ at: NOW - 1199, from: "session:a", rel: "spawned", to: "session:b", src: "code", conf: null }];
const STATS = { edges: { code: { spawned: 1 } }, unresolved: [] };
const TIMELINE = { sessions: {}, events: [], spans: [], decisions: [] };

const reads = [];
const sockets = new Set();
let refuse = false;
let oldDaemon = false;   // an init without "ledger": a daemon from before claunch-5cijd.19
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj, status = 200) => { res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" }); res.end(JSON.stringify(obj)); };
  if (p.startsWith("/api/")) {
    if (["/api/attention/events", "/api/refgraph/edges", "/api/refgraph/stats", "/api/timeline/view"].includes(p)) reads.push(p);
    const since = Number(url.searchParams.get("since")), until = Number(url.searchParams.get("until"));
    if (p === "/api/daemon") return json({ version: "fixture", boot_id: "test", uptime: 60 });
    if (p === "/api/sessions") return json({ sessions: [], llm_configured: false });
    if (p === "/api/attention/events") return json({ since, until, events: EVENTS.filter((e) => e.at >= since && e.at <= until), truncated: false });
    if (p === "/api/refgraph/edges") return json({ edges: EDGES, nodes: {}, owners: {} });
    if (p === "/api/refgraph/stats") return json(STATS);
    if (p === "/api/timeline/view") return json(TIMELINE);
    return json({}, 404);
  }
  const rel = p === "/" ? "index.html" : p.replace(/^\/static\//, "");
  const file = path.join(root, rel);
  if (!file.startsWith(root) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404); res.end(); return; }
  res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
  res.end(fs.readFileSync(file));
});
// The control socket: the handshake and unmasked text frames out; what the
// page sends is read and dropped.
server.on("upgrade", (req, sock) => {
  if (!req.url.startsWith("/api/control/ws") || refuse) { sock.end("HTTP/1.1 503 Service Unavailable\r\n\r\n"); return; }
  const accept = crypto.createHash("sha1").update(req.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  sock.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  sockets.add(sock);
  // a read over the socket is answered as the HTTP fixture would: not here
  let buf = Buffer.alloc(0);
  sock.on("data", (chunk) => {
    buf = Buffer.concat([buf, chunk]);
    for (;;) {
      if (buf.length < 2) return;
      let len = buf[1] & 127, off = 2;
      if (len === 126) { if (buf.length < 4) return; len = buf.readUInt16BE(2); off = 4; }
      else if (len === 127) { if (buf.length < 10) return; len = Number(buf.readBigUInt64BE(2)); off = 10; }
      const masked = !!(buf[1] & 128), mask = masked ? buf.subarray(off, off + 4) : null;
      if (masked) off += 4;
      if (buf.length < off + len) return;
      const op = buf[0] & 15, data = Buffer.from(buf.subarray(off, off + len));
      buf = buf.subarray(off + len);
      if (mask) for (let i = 0; i < data.length; i++) data[i] ^= mask[i & 3];
      if (op !== 1) continue;
      let msg; try { msg = JSON.parse(data.toString()); } catch { continue; }
      if (msg.type === "read") {
        send(sock, { type: "read_result", id: msg.id, answers: {},
          errors: Object.fromEntries(msg.paths.map((x) => [x, "fixture"])), statuses: Object.fromEntries(msg.paths.map((x) => [x, 404])) });
      }
    }
  });
  sock.on("close", () => sockets.delete(sock));
  sock.on("error", () => sockets.delete(sock));
  send(sock, { type: "init", boot_id: "test", version: "fixture", ...(oldDaemon ? {} : { ledger: true }) });
});
function send(sock, obj) {
  const data = Buffer.from(JSON.stringify(obj));
  const head = data.length < 126 ? Buffer.from([0x81, data.length]) : Buffer.from([0x81, 126, data.length >> 8, data.length & 255]);
  sock.write(Buffer.concat([head, data]));
}
const push = (obj) => { for (const s of sockets) send(s, obj); return sockets.size; };
const dropAll = () => { for (const s of sockets) s.destroy(); sockets.clear(); };

(async () => {
  await safeListen(server);
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  const errors = [];
  try {
    const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } });
    await ctx.addInitScript(() => { try { localStorage.setItem("claunch_token:/", "fixture-token"); } catch { /* */ } });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => errors.push(String(e)));
    if (process.env.ATTNPANEL_DEBUG) page.on("console", (m) => console.log("console:", m.type(), m.text()));
    if (process.env.ATTNPANEL_DEBUG) page.on("pageerror", (e) => console.log("pageerror:", String(e)));
    const drawn = () => page.waitForFunction(() => {
      const b = document.querySelector("#attn-panel .attn-panel-body");
      const c = globalThis.AttnPanel && AttnPanel.controller();
      return b && b.dataset.booted === "1" && c && c.st.busy === 0 && !!b.querySelector("#ap-chart .node");
    }, null, { timeout: HARNESS_TIMEOUT });
    const linked = () => page.waitForFunction(() => document.querySelector("#attn-panel .attn-panel-live").dataset.live === "push", null, { timeout: HARNESS_TIMEOUT });

    // 1. #/context opens the panel and goes back
    await page.goto(`${base}#/`);
    await page.waitForFunction(() => typeof booted !== "undefined" && booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { location.hash = "#/context"; });
    await page.waitForSelector("#attn-panel:not([hidden])");
    await page.waitForFunction(() => location.hash === "#/");
    assert.ok(await page.$eval("#attn-panel", (e) => e.classList.contains("attn-panel-appear")
      || getComputedStyle(e).animationName === "attn-panel-appear"), "the panel appears with its animation");
    await drawn();
    assert.equal(await page.$$eval("iframe.context-frame", (f) => f.length), 0, "no iframe");
    assert.equal(await page.$eval("#attn-panel .attn-panel-body", (b) => b.classList.contains("attnpath")), true);
    assert.equal(await page.$$eval("#attn-panel #ap-chart .node", (n) => n.length) > 0, true, "the picture is drawn");

    // 7. the dashboard's rules stay out
    const css = await page.evaluate(() => {
      const b = document.querySelector("#attn-panel #ap-reload");
      return { notices: [document.querySelectorAll("#notice").length <= 1, !!document.querySelector("#attn-panel #ap-notice")],
        font: getComputedStyle(b).fontSize, bodyFont: getComputedStyle(document.querySelector("#attn-panel .attn-panel-body")).fontSize };
    });
    assert.deepEqual(css.notices, [true, true]);
    assert.equal(css.font, css.bodyFont, "the picture's buttons take its own font (13px), not the dashboard's");
    assert.equal(css.bodyFont, "13px");

    // 2. it stays across pages and comes back after a reload where it was moved
    await linked();
    const head = await page.$("#attn-panel .attn-panel-title");
    const hb = await head.boundingBox();
    await page.mouse.move(hb.x + 20, hb.y + 5);
    await page.mouse.down();
    await page.mouse.move(hb.x - 180, hb.y - 100, { steps: 5 });
    await page.mouse.up();
    const moved = await page.evaluate(() => ({ x: AttnPanel.state.x, y: AttnPanel.state.y }));
    for (const h of ["#/meshes", "#/new", "#/"]) {
      await page.evaluate((x) => { location.hash = x; }, h);
      await page.waitForFunction((x) => location.hash === x, h);
      await page.waitForTimeout(150);
      assert.equal(await page.$eval("#attn-panel", (e) => e.hidden), false, `still open on ${h}`);
    }
    await page.reload();
    await page.waitForSelector("#attn-panel:not([hidden])");
    await drawn();
    const back = await page.$eval("#attn-panel", (e) => ({ x: parseFloat(e.style.left), y: parseFloat(e.style.top) }));
    assert.deepEqual(back, moved, "the reload keeps where it was moved");

    // 3. a ledger frame re-reads only its parts; the new node is marked
    await linked();
    await page.waitForTimeout(300);
    reads.length = 0;
    const before = await page.evaluate(() => AttnPanel.controller().st.refreshes);
    EVENTS.push(ev(NOW - 60, "session.open", "d", { refs: ["parent:a"] }));
    EVENTS.at(-1).at = Math.floor(Date.now() / 1000) - 30;
    assert.ok(push({ type: "ledger", seq: 7, parts: ["events"] }) > 0, "a control socket is open");
    await page.waitForFunction((n) => AttnPanel.controller().st.refreshes > n && AttnPanel.controller().st.busy === 0, before);
    assert.deepEqual([...new Set(reads)].sort(), ["/api/attention/events", "/api/timeline/view"], `only the named parts (${reads})`);
    const anim = await page.evaluate(() => ({ ...AttnPanel.controller().st.anim,
      enter: !!document.querySelector('#attn-panel .node.ap-enter[data-session="d"]'),
      changed: !!document.querySelector('#attn-panel .node.ap-changed[data-session="d"]'),
      reads: AttnPanel.controller().st.reads }));
    assert.equal(anim.enter, true, "the new node appears");
    assert.equal(anim.changed, true, "the new node is marked changed");
    assert.equal(anim.reduced, false);
    assert.ok(anim.entered >= 1 && anim.changed >= 1, JSON.stringify(anim));
    assert.ok(anim.moved >= 1, `the rows under the new one slide (${JSON.stringify(anim)})`);
    assert.deepEqual(anim.reads.sort(), ["events", "timeline"]);
    await page.waitForTimeout(1700);
    assert.equal(await page.$$eval("#attn-panel .ap-changed, #attn-panel .ap-enter", (e) => e.length), 0, "the marks go after 1.5 s");
    const n1 = await page.evaluate(() => AttnPanel.controller().st.refreshes);
    push({ type: "ledger", seq: 7, parts: ["events"] });
    await page.waitForTimeout(400);
    assert.equal(await page.evaluate(() => AttnPanel.controller().st.refreshes), n1, "the same seq again reads nothing");

    // 4. the socket down: polls; back: one read, no more polls
    await page.evaluate(() => AttnPanel.configure({ pollMs: 400 }));
    refuse = true;
    dropAll();
    await page.waitForFunction(() => document.querySelector("#attn-panel .attn-panel-live").dataset.live === "poll");
    const p0 = await page.evaluate(() => AttnPanel.stats.polls);
    reads.length = 0;
    await page.waitForFunction((n) => AttnPanel.stats.polls >= n + 2, p0, { timeout: HARNESS_TIMEOUT });
    assert.ok(reads.includes("/api/refgraph/edges"), "a poll reads everything");
    refuse = false;
    await linked();
    await page.waitForFunction(() => AttnPanel.stats.refreshes.some((r) => r.why === "reconnect"));
    const p1 = await page.evaluate(() => AttnPanel.stats.polls);
    await page.waitForTimeout(1000);
    assert.equal(await page.evaluate(() => AttnPanel.stats.polls), p1, "no polls while the socket is up");

    // 4b. a daemon that does not say "ledger" in its init: polled while up
    oldDaemon = true;
    dropAll();
    await page.waitForFunction(() => AttnPanel.stats.reconnects >= 2, null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.$eval("#attn-panel .attn-panel-live", (e) => e.dataset.live), "poll");
    const q0 = await page.evaluate(() => AttnPanel.stats.polls);
    await page.waitForFunction((n) => AttnPanel.stats.polls >= n + 2, q0, { timeout: HARNESS_TIMEOUT });
    oldDaemon = false;
    dropAll();
    await linked();

    // 5. reduced motion
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.waitForFunction(() => AttnPanel.controller().st.busy === 0);
    const r0 = await page.evaluate(() => AttnPanel.controller().st.refreshes);
    EVENTS.push(ev(Math.floor(Date.now() / 1000) - 5, "session.open", "e", { refs: ["parent:a"] }));
    push({ type: "ledger", seq: 8, parts: ["events"] });
    await page.waitForFunction((n) => AttnPanel.controller().st.refreshes > n && AttnPanel.controller().st.busy === 0, r0);
    const still = await page.evaluate(() => {
      const nd = document.querySelector('#attn-panel .node.ap-changed[data-session="e"] .nd');
      return { anim: AttnPanel.controller().st.anim, name: nd && getComputedStyle(nd).animationName,
        stroke: nd && getComputedStyle(nd).strokeWidth, filter: nd && getComputedStyle(nd).filter,
        moving: document.querySelectorAll("#attn-panel .ap-moving").length };
    });
    assert.equal(still.anim.reduced, true);
    assert.equal(still.anim.moved, 0, "nothing slides");
    assert.equal(still.moving, 0);
    assert.equal(still.name, "none", "the changed mark has no animation");
    // the emphasis is a halo around the mark, its own stroke unchanged (claunch-5cijd.23)
    assert.equal(still.stroke, "2px", "the changed mark keeps its stroke");
    assert.match(still.filter || "", /drop-shadow/, "the changed mark is static, with a halo");
    await page.emulateMedia({ reducedMotion: "no-preference" });

    // 6. maximize, minimize, close
    await page.click('#attn-panel [data-act="max"]');
    const mb = await page.$eval("#attn-panel", (e) => e.getBoundingClientRect().toJSON());
    assert.deepEqual([mb.left, mb.top, Math.round(mb.right), Math.round(mb.bottom)], [8, 8, 1392, 892], "maximized: the window less 8 px");
    await page.click('#attn-panel [data-act="max"]');
    await page.click('#attn-panel [data-act="min"]');
    assert.equal(await page.$eval("#attn-panel .attn-panel-body", (b) => b.hidden), true, "minimized: the head only");
    await page.evaluate(() => { location.hash = "#/context"; });
    await page.waitForFunction(() => location.hash === "#/" && !document.querySelector("#attn-panel .attn-panel-body").hidden);
    await page.click('#attn-panel [data-act="close"]');
    assert.equal(await page.$eval("#attn-panel", (e) => e.hidden), true);
    await page.reload();
    await page.waitForFunction(() => typeof booted !== "undefined" && booted === true, null, { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.evaluate(() => !document.querySelector("#attn-panel") || document.querySelector("#attn-panel").hidden), true, "closed stays closed");

    // entered directly at #/context: the panel, and Home under it
    await page.goto(`${base}#/context`);
    await page.waitForSelector("#attn-panel:not([hidden])");
    await page.waitForFunction(() => location.hash === "#/" && booted === true, null, { timeout: HARNESS_TIMEOUT });
    await drawn();
    assert.equal(await page.$eval("#home-view", (e) => e.classList.contains("hidden")), false, "Home is routed under the panel");

    assert.deepEqual(errors, []);
    console.log("attnpanel: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
