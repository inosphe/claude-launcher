// The Ulanzi Deck plugin (tools/ulanzi, claunch-h2fou) against a fake Ulanzi
// Studio and a fake claunch daemon. argv[2] is a scratch directory the
// caller owns (pytest's tmp_path); nothing is written anywhere else.
"use strict";
const assert = require("assert");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const net = require("net");
const path = require("path");
const { spawn } = require("child_process");

const ROOT = path.join(__dirname, "..", "..");
const PLUGIN = path.join(ROOT, "tools", "ulanzi", "com.ulanzi.claunch.ulanziPlugin");
const P = (f) => path.join(PLUGIN, "plugin", f);
const { WsClient, encodeFrame, decodeFrames } = require(P("ws.js"));
const { UlanziHost } = require(P("host.js"));
const claunch = require(P("claunch.js"));
const keys = require(P("keys.js"));
const render = require(P("render.js"));
const SCRATCH = process.argv[2];
assert.ok(SCRATCH && fs.existsSync(SCRATCH), "pass a scratch directory");

const PFX = "com.ulanzi.ulanzistudio.claunch";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, ms = 5000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { const v = fn(); if (v) return v; await sleep(20); }
  throw new Error("timed out waiting");
}

/* A WebSocket server of the smallest kind: one socket at a time. */
function wsServer() {
  const srv = { got: [], sock: null };
  srv.server = net.createServer((sock) => {
    srv.sock = sock;
    let buf = Buffer.alloc(0);
    let shaken = false;
    sock.on("data", (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      if (!shaken) {
        const end = buf.indexOf("\r\n\r\n");
        if (end < 0) return;
        const head = buf.subarray(0, end).toString();
        buf = buf.subarray(end + 4);
        const key = /sec-websocket-key:\s*(\S+)/i.exec(head)[1];
        const accept = crypto.createHash("sha1").update(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
        sock.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
        shaken = true;
      }
      const { frames, rest } = decodeFrames(buf);
      buf = rest;
      for (const f of frames) srv.got.push(f);
    });
  });
  srv.sendRaw = (fin, opcode, text) => {
    const body = Buffer.from(text);
    const head = Buffer.from([(fin ? 0x80 : 0) | opcode, body.length]);
    srv.sock.write(Buffer.concat([head, body]));
  };
  srv.send = (obj) => srv.sendRaw(true, 1, JSON.stringify(obj));
  srv.texts = () => srv.got.filter((f) => f.opcode === 1).map((f) => JSON.parse(f.payload.toString()));
  return new Promise((res) => srv.server.listen(0, "127.0.0.1", () => { srv.port = srv.server.address().port; res(srv); }));
}

async function testWs() {
  const srv = await wsServer();
  const c = new WsClient(`ws://127.0.0.1:${srv.port}`);
  const msgs = [];
  c.on("message", (m) => msgs.push(m));
  c.connect();
  await until(() => c.open);
  // a fragmented text message with a ping in the middle
  srv.sendRaw(false, 1, "hel");
  srv.sendRaw(true, 9, "pp");
  srv.sendRaw(true, 0, "lo");
  await until(() => msgs.length === 1);
  assert.strictEqual(msgs[0], "hello");
  const big = "x".repeat(70000);
  c.send(big);
  c.send("ü");
  await until(() => srv.got.filter((f) => f.opcode === 1).length === 2);
  const texts = srv.got.filter((f) => f.opcode === 1).map((f) => f.payload.toString("utf8"));
  assert.strictEqual(texts[0], big, "a 64-bit length frame, masked");
  assert.strictEqual(texts[1], "ü");
  assert.ok(srv.got.some((f) => f.opcode === 0xa && f.payload.toString() === "pp"), "ping answered");
  c.close();
  srv.server.close();
  // the framing pair round-trips
  const one = decodeFrames(encodeFrame(1, "abc"));
  assert.strictEqual(one.frames[0].payload.toString(), "abc");
}

async function testHost() {
  const srv = await wsServer();
  const h = new UlanziHost(PFX, ["127.0.0.1", String(srv.port), "en"]);
  const added = [];
  h.on("add", (m) => added.push(m));
  h.connect();
  await until(() => srv.texts().length >= 1);
  assert.deepStrictEqual(srv.texts()[0], { code: 0, cmd: "connected", uuid: PFX });
  srv.send({ cmd: "add", uuid: `${PFX}.status`, key: "1_0", actionid: "a1", param: { kind: "qa" } });
  srv.send({ code: 0, cmd: "state" });   // an answer, not a request: ignored
  await until(() => added.length === 1);
  assert.strictEqual(added[0].context, `${PFX}.status___1_0___a1`);
  const ack = await until(() => srv.texts().find((t) => t.cmd === "add"));
  assert.strictEqual(ack.code, 0, "the main service acknowledges a request");
  h.setText(added[0].context, "QA\n2");
  const st = await until(() => srv.texts().find((t) => t.cmd === "state"));
  assert.deepStrictEqual(st.param.statelist[0], { uuid: `${PFX}.status`, key: "1_0", actionid: "a1",
    type: 0, state: 0, textData: "QA\n2", showtext: true });
  h.stop();
  srv.server.close();
}

/* A fake claunch daemon: health without a token, the rest with it. */
function fakeDaemon(token) {
  const d = { posts: [], clients: { clients: [], auto: null } };
  d.server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      const json = (code, obj) => { res.writeHead(code, { "Content-Type": "application/json" }); res.end(JSON.stringify(obj)); };
      if (req.url === "/api/health") return json(200, { ok: true });
      if (req.headers.authorization !== `Bearer ${token}`) return json(401, { error: "auth" });
      if (req.url === "/api/ui/clients") return json(200, d.clients);
      if (req.url === "/api/spawn-requests") {
        return json(200, { requests: [
          { status: "approved", session: "old", requested_at: "2026-01-01" },
          { status: "pending", session: "s-late", requested_at: "2026-12-02" },
          { status: "failed", session: "s-early", requested_at: "2026-12-01" }] });
      }
      if (req.url === "/api/qa/rail") return json(200, { sessions: { s1: { unresolved: 2, waiting: [] } } });
      if (req.url.startsWith("/api/sessions")) return json(200, { counts: { running: 5 } });
      if (req.url === "/api/ui/command" && req.method === "POST") {
        d.posts.push(JSON.parse(body));
        return json(200, d.delivered === false ? { delivered: false, reason: "none" } : { delivered: true });
      }
      json(404, {});
    });
  });
  return new Promise((res) => d.server.listen(0, "127.0.0.1", () => { d.port = d.server.address().port; res(d); }));
}

function writeDaemonDir(dir, port, token, host = "0.0.0.0") {
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, "daemon.json"), JSON.stringify({ host, port }));
  fs.writeFileSync(path.join(dir, "token"), token + "\n");
}

async function testClaunch(home, daemon) {
  writeDaemonDir(path.join(home, "daemon"), daemon.port, "tok");
  // a named instance whose daemon is not running
  const dead = net.createServer();
  await new Promise((r) => dead.listen(0, "127.0.0.1", r));
  const deadPort = dead.address().port;
  dead.close();
  writeDaemonDir(path.join(home, "daemons", "gone"), deadPort, "tok2");
  fs.mkdirSync(path.join(home, "daemons", "empty"), { recursive: true });
  assert.deepStrictEqual(claunch.daemonDirs(home).map((e) => e.id), ["default", "gone"]);
  const addr = claunch.address(path.join(home, "daemon"));
  assert.deepStrictEqual(addr, { host: "127.0.0.1", port: daemon.port, token: "tok" });
  const live = await claunch.discover(home);
  assert.deepStrictEqual(live.map((d) => d.id), ["default"]);
  const r = await live[0].get("/api/ui/clients");
  assert.ok(r.ok && Array.isArray(r.json.clients));
  assert.strictEqual(live[0].webUrl("#/s/x"), `http://127.0.0.1:${daemon.port}/#/s/x`);
}

function testRender() {
  const url = render.keyImage("Approve\n12", "#3a2b2b");
  assert.ok(url.startsWith("data:image/png;base64,"));
  const png = Buffer.from(url.split(",")[1], "base64");
  assert.strictEqual(png.readUInt32BE(16), 144, "144 wide");
  assert.strictEqual(png.readUInt32BE(20), 144, "144 high");
  // the IHDR chunk's CRC is the standard one
  assert.strictEqual(render.crc32(png.subarray(12, 29)), png.readUInt32BE(29));
  assert.notStrictEqual(url, render.keyImage("Approve\n13", "#3a2b2b"), "the text changes the image");
  assert.deepStrictEqual(render.fit("12", 5), { line: "12", scale: 5 });
  const cut = render.fit("s1469-qf1-promises-long", 3);
  assert.strictEqual(cut.scale, 2);
  assert.ok(cut.line.endsWith("\u2026") && Array.from(cut.line).length <= 11, cut.line);
}

function testKeys() {
  assert.strictEqual(keys.actionOf(`${PFX}.prev`), "prev");
  assert.strictEqual(keys.actionOf(`${PFX}.nope`), "");
  const fig = keys.figures({
    spawnRequests: { requests: [{ status: "pending", session: "b", requested_at: "2" },
                                { status: "failed", session: "a", requested_at: "1", id: 41 },
                                { status: "approved", session: "z", requested_at: "0" }] },
    qaRail: { sessions: { s1: { unresolved: 1, waiting: [{ id: "q2", updated_at: "5" }] },
                          s2: { unresolved: 2, waiting: [{ id: "q1", updated_at: "3" }] } } },
    sessions: { counts: { running: 7 } },
  });
  assert.deepStrictEqual(fig.approvals, { count: 2, first: { session: "a", id: "41" } });
  assert.deepStrictEqual(fig.qa, { count: 3, first: { session: "s2", item: "q1" } });
  assert.strictEqual(fig.sessions.count, 7);
  assert.deepStrictEqual(keys.figures({}), { approvals: null, qa: null, sessions: null });
  const row = { client_id: "c1", label: "Chrome · Windows", session: "s-current-long-name", prev: "s-p", next: "" };
  const view = { figures: fig, row, target: "auto", daemon: { label: "default" } };
  assert.strictEqual(keys.render("status", { kind: "qa" }, view), "QA\n3");
  assert.strictEqual(keys.render("status", {}, { ...view, figures: null }), "Approve\n-");
  assert.strictEqual(keys.render("prev", {}, view), "◀ Prev\ns-p");
  assert.strictEqual(keys.render("next", {}, view), "Next ▶\n-");
  assert.strictEqual(keys.render("pane", { pane: "run" }, view), "Run\ns-current…");
  assert.strictEqual(keys.render("browser", {}, { ...view, row: null }), "Browser\nAuto\n(none)");
  assert.strictEqual(keys.render("daemon", {}, { ...view, daemon: null }), "Daemon\noff");
  assert.deepStrictEqual(keys.press("status", { kind: "qa" }, view),
    { action: "open_pane", args: { session: "s2", pane: "qa", item: "q1" }, fallback: "#/s/s2?pane=qa&item=q1" });
  // the approvals key opens the asking session and puts its gate card up
  assert.deepStrictEqual(keys.press("status", {}, view),
    { action: "show_gate", args: { type: "spawn", rid: "41", session: "a" }, fallback: "#/s/a" });
  const noId = { ...view, figures: { ...fig, approvals: { count: 1, first: { session: "a", id: "" } } } };
  assert.deepStrictEqual(keys.press("status", {}, noId),
    { action: "open_session", args: { session: "a" }, fallback: "#/s/a" });
  assert.deepStrictEqual(keys.press("pane", { pane: "bogus" }, view),
    { action: "open_pane", args: { pane: "threads" }, fallback: "#/s/s-current-long-name?pane=threads" });
  assert.strictEqual(keys.press("prev", {}, view).fallback, null);
  assert.strictEqual(keys.cycle(["a", "b"], "b"), "a");
  assert.strictEqual(keys.cycle(["a", "b"], "x"), "a");
  assert.deepStrictEqual(keys.targetRow({ clients: [row], auto: "c1" }, "auto"), row);
  assert.strictEqual(keys.targetRow({ clients: [row], auto: null }, "auto"), null);
}

async function testApp(home, daemon) {
  // the whole main service, started the way Ulanzi Studio starts it
  const srv = await wsServer();
  daemon.clients = { clients: [{ client_id: "c1", label: "Desk", session: "s9", prev: "s8", next: "", local: true }], auto: "c1" };
  const child = spawn(process.execPath, [P("app.js"), "127.0.0.1", String(srv.port), "en"], {
    env: { ...process.env, CLAUDE_LAUNCHER_HOME: home }, stdio: ["ignore", "pipe", "pipe"] });
  let errOut = "";
  child.stderr.on("data", (c) => (errOut += c));
  try {
    await until(() => srv.texts().some((t) => t.cmd === "connected"));
    srv.send({ cmd: "add", uuid: `${PFX}.prev`, key: "0_0", actionid: "p", param: {} });
    srv.send({ cmd: "add", uuid: `${PFX}.status`, key: "0_1", actionid: "s", param: { kind: "sessions" } });
    // the key text is drawn into the image the plugin sends (state type 1)
    const shown = (action, text) => srv.texts().some((t) => t.cmd === "state" &&
      t.param.statelist[0].type === 1 &&
      t.param.statelist[0].data === render.keyImage(text, keys.colourOf(action)));
    await until(() => shown("prev", "◀ Prev\ns8") && shown("status", "Running\n5"), 8000);
    // one press may arrive as run and keyup both: it acts once
    srv.send({ cmd: "run", uuid: `${PFX}.prev`, key: "0_0", actionid: "p" });
    srv.send({ cmd: "keyup", uuid: `${PFX}.prev`, key: "0_0", actionid: "p" });
    await until(() => daemon.posts.length === 1);
    assert.deepStrictEqual(daemon.posts[0], { target: "auto", action: "session_prev", args: {} });
    await sleep(700);
    assert.strictEqual(daemon.posts.length, 1, "the keyup of the same press is dropped");
    // a key held past the old 600 ms window still acts once (review of #2540)
    srv.send({ cmd: "run", uuid: `${PFX}.prev`, key: "0_0", actionid: "p" });
    await until(() => daemon.posts.length === 2);
    await sleep(700);
    srv.send({ cmd: "keyup", uuid: `${PFX}.prev`, key: "0_0", actionid: "p" });
    await sleep(300);
    assert.strictEqual(daemon.posts.length, 2, "a long press's keyup is dropped");
    // a press that arrives as keyup alone (Ulanzi Studio 3.1.9) acts
    srv.send({ cmd: "keyup", uuid: `${PFX}.prev`, key: "0_0", actionid: "p" });
    await until(() => daemon.posts.length === 3);
    // and a run right after it, the same press, is dropped
    srv.send({ cmd: "run", uuid: `${PFX}.prev`, key: "0_0", actionid: "p" });
    await sleep(300);
    assert.strictEqual(daemon.posts.length, 3, "the run after a keyup of the same press is dropped");
    await sleep(700);
    // nobody took the command: the dashboard is opened in a new tab
    daemon.delivered = false;
    srv.send({ cmd: "run", uuid: `${PFX}.status`, key: "0_1", actionid: "s" });
    const opened = await until(() => srv.texts().find((t) => t.cmd === "openurl"));
    assert.strictEqual(opened.url, `http://127.0.0.1:${daemon.port}/#/`);
    // prev with nobody to take it: an alert, no new tab
    await sleep(700);
    srv.send({ cmd: "run", uuid: `${PFX}.prev`, key: "0_0", actionid: "p" });
    await until(() => srv.texts().some((t) => t.cmd === "showAlert"));
  } catch (err) {
    err.message += "\nplugin stderr:\n" + errOut;
    throw err;
  } finally {
    child.kill();
    srv.server.close();
  }
}

(async () => {
  await testWs();
  await testHost();
  testKeys();
  testRender();
  const home = path.join(SCRATCH, "launcher-home");
  const daemon = await fakeDaemon("tok");
  try {
    await testClaunch(home, daemon);
    await testApp(home, daemon);
  } finally {
    daemon.server.close();
  }
  console.log("ulanzi_plugin_logic ok");
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
