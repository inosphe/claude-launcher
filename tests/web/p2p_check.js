/* The control socket over a WebRTC DataChannel (claunch-mhzt4).

   Two halves, both run against the shipped files:

     - static/p2p.js on its own: the framing the daemon's p2p.py also speaks
       (a header byte, fragments of at most 16 KiB), the DirectSocket that
       stands in for a WebSocket, and one Link negotiation against a fake
       RTCPeerConnection -- the offer waits for gathering or its cap, later
       candidates trickle, the nonce is the first thing on the channel, and
       the link is ready only when the daemon's init comes back over it;
     - app.js's side: when to try (only through the tunnel, only when the
       daemon's init offers it), moving onto the channel (controlAdopt), the
       relay socket answering the reads it was already carrying, and the
       fallback when the channel closes mid-read or mid-keystroke -- the read
       is handed back for its HTTP retry, terminals get their 1006, and the
       socket reopens through the relay with the next P2P try on backoff.

   The relay stays the fallback at every step; nothing here may leave the
   page without a control socket road. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const p2pSrc = fs.readFileSync(path.join(STATIC, "p2p.js"), "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const head = src.lastIndexOf("async ", start) === start - 6 ? start - 6 : start;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

function constOf(name) {
  const m = new RegExp(`const ${name} = ([^;]+);`).exec(src);
  if (!m) throw new Error("missing const " + name);
  return m[1];
}

/* p2p.js publishes on globalThis; load a private copy per call. */
function loadP2P() {
  const g = {};
  new Function("globalThis", p2pSrc)(g);
  return g.ClaunchP2P;
}

function timers() {
  const list = [];
  return {
    list,
    setTimeout: (fn, ms) => { list.push({ fn, ms, cancelled: false }); return list.length - 1; },
    clearTimeout: (id) => { if (typeof id === "number" && list[id]) list[id].cancelled = true; },
    pending: () => list.filter((t) => !t.cancelled && !t.fired),
    fire: (t) => { t.fired = true; t.fn(); },
  };
}

const tick = () => new Promise((r) => setImmediate(r));

/* ---- a fake DataChannel and RTCPeerConnection -------------------------- */
class FakeDC {
  constructor(label, opts) {
    this.label = label;
    this.opts = opts;
    this.sent = [];
    this.bufferedAmount = 0;
    this.closed = false;
  }
  send(data) { if (this.closed) throw new Error("closed"); this.sent.push(new Uint8Array(data)); }
  close() { if (this.closed) return; this.closed = true; if (this.onclose) this.onclose(); }
  // -- what the far end does --
  opened() { if (this.onopen) this.onopen(); }
  deliver(bytes) { this.onmessage({ data: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) }); }
}

function fakeRTC() {
  const made = [];
  class FakePC {
    constructor(config) {
      this.config = config;
      this.iceGatheringState = "new";
      this.connectionState = "new";
      this.localDescription = null;
      this.remote = null;
      this.closed = false;
      made.push(this);
    }
    createDataChannel(label, opts) { this.dc = new FakeDC(label, opts); return this.dc; }
    async createOffer() { return { type: "offer", sdp: "v=0\r\na=candidate:1 1 udp 1 192.168.0.2 5000 typ host\r\n" }; }
    async setLocalDescription(d) { this.localDescription = d; this.iceGatheringState = "gathering"; }
    async setRemoteDescription(d) { this.remote = d; }
    close() { this.closed = true; }
    // -- what ICE does --
    gathered(extra) {
      if (extra) this.localDescription = { type: "offer", sdp: this.localDescription.sdp + extra };
      this.iceGatheringState = "complete";
      if (this.onicegatheringstatechange) this.onicegatheringstatechange();
    }
    candidate(c) { this.onicecandidate({ candidate: c }); }
    state(s) { this.connectionState = s; if (this.onconnectionstatechange) this.onconnectionstatechange(); }
  }
  return { FakePC, made };
}

function text(bytes) { return new TextDecoder().decode(bytes); }

/* ---- 1. framing round trip --------------------------------------------- */
function framingRoundTrip() {
  const P = loadP2P();
  const small = P.encode("hello");
  assert.strictEqual(small.length, 1);
  assert.strictEqual(small[0][0], 0, "text, last fragment");
  const asm = new P.Reassembler();
  assert.deepStrictEqual(asm.feed(small[0]), { binary: false, data: "hello" });

  // A multibyte string past three fragments: split on bytes, joined whole.
  const big = "가".repeat(20000);                 // 60000 bytes of UTF-8
  const parts = P.encode(big);
  assert.strictEqual(parts.length, 4);
  for (const p of parts) assert.ok(p.length <= P.FRAGMENT + 1, "a fragment fits");
  assert.ok(parts.slice(0, 3).every((p) => p[0] & 2), "more on all but the last");
  assert.strictEqual(parts[3][0] & 2, 0);
  let got = null;
  for (const p of parts) got = asm.feed(p) || got;
  assert.strictEqual(got.data, big);

  const bin = P.encode(Uint8Array.of(0, 1, 2, 255));
  assert.strictEqual(bin[0][0], 1, "binary flag");
  const back = asm.feed(bin[0]);
  assert.strictEqual(back.binary, true);
  assert.deepStrictEqual([...new Uint8Array(back.data)], [0, 1, 2, 255]);

  assert.deepStrictEqual(asm.feed(P.encode("")[0]), { binary: false, data: "" });
  assert.throws(() => asm.feed("text"), /binary/);
  assert.throws(() => asm.feed(new Uint8Array(0)), /empty/);
  asm.feed(Uint8Array.of(2, 65));                 // text, more to come
  assert.throws(() => asm.feed(Uint8Array.of(1, 66)), /kind changed/);
}

/* ---- 2. a Link: offer, trickle, nonce, init ---------------------------- */
async function linkNegotiates() {
  const P = loadP2P();
  const { FakePC, made } = fakeRTC();
  const t = timers();
  const signals = [];
  let ready = null;
  let failed = null;
  const link = new P.Link({
    id: "L1", stun: ["stun:stun.example:3478"], RTC: FakePC,
    setTimeout: t.setTimeout, clearTimeout: t.clearTimeout,
    signal: (f) => { signals.push(f); return true; },
    onReady: (sock) => { ready = sock; },
    onFail: (r) => { failed = r; },
  });
  link.start();
  await tick();
  const pc = made[0];
  assert.deepStrictEqual(pc.config.iceServers, [{ urls: "stun:stun.example:3478" }]);
  assert.strictEqual(pc.dc.label, "claunch-control");
  assert.strictEqual(pc.dc.opts.ordered, true);

  // A candidate before the offer is held, not sent ahead of it.
  pc.candidate({ candidate: "candidate:2 1 udp 1 10.0.0.1 6000 typ host", sdpMid: "0", sdpMLineIndex: 0 });
  assert.strictEqual(signals.length, 0, "nothing before gathering completes");
  pc.gathered("a=candidate:2 1 udp 1 10.0.0.1 6000 typ host\r\n");
  await tick();
  assert.strictEqual(signals[0].type, "p2p_offer");
  assert.strictEqual(signals[0].id, "L1");
  // The held candidate is already in the offer: not sent twice.
  assert.strictEqual(signals.length, 1);

  // Found after the offer: trickled, then the end marker.
  pc.candidate({ candidate: "candidate:3 1 udp 1 1.2.3.4 7000 typ srflx", sdpMid: "0", sdpMLineIndex: 0 });
  pc.candidate(null);
  assert.deepStrictEqual(signals.slice(1).map((f) => f.type), ["p2p_ice", "p2p_ice"]);
  assert.strictEqual(signals[1].candidate.candidate, "candidate:3 1 udp 1 1.2.3.4 7000 typ srflx");
  assert.strictEqual(signals[2].candidate, null);

  // Somebody else's answer is not ours.
  assert.strictEqual(link.handle({ type: "p2p_answer", id: "other", sdp: "x", nonce: "n" }), false);
  assert.strictEqual(link.handle({ type: "p2p_answer", id: "L1", sdp: "v=0 answer", nonce: "N0NCE",
    nat: "sequential base 10400", predicted: 16, answer_ms: 820 }), true);
  await tick();
  assert.deepStrictEqual(link.answer, { nat: "sequential base 10400", predicted: 16, answer_ms: 820 });
  assert.strictEqual(pc.remote.sdp, "v=0 answer");

  // The channel opens: the nonce goes first, as text.
  pc.dc.opened();
  assert.strictEqual(pc.dc.sent.length, 1);
  assert.strictEqual(pc.dc.sent[0][0], 0);
  assert.strictEqual(text(pc.dc.sent[0].subarray(1)), "N0NCE");
  assert.strictEqual(ready, null, "open is not ready: the daemon has not answered");

  // Anything but init is not the daemon accepting us.
  pc.dc.deliver(P.encode(JSON.stringify({ type: "pong" }))[0]);
  assert.strictEqual(ready, null);
  pc.dc.deliver(P.encode(JSON.stringify({ type: "init", v: 1 }))[0]);
  assert.ok(ready, "ready on init");
  assert.strictEqual(ready.transport, "p2p");
  assert.strictEqual(ready.readyState, 1);
  assert.strictEqual(failed, null);
  assert.strictEqual(t.pending().length, 0, "the ready timeout is disarmed");

  // Ready, and ICE fails: the socket reports closed at once with 1006.
  let closed = null;
  ready.onclose = (ev) => { closed = ev.code; };
  pc.state("failed");
  assert.strictEqual(closed, 1006);
  assert.strictEqual(failed, null, "onFail is never called after ready");
}

/* ---- 3. a Link fails once, and says bye -------------------------------- */
async function linkFails() {
  const P = loadP2P();
  // The daemon refuses: one failure, one bye, the pc closed.
  {
    const { FakePC, made } = fakeRTC();
    const t = timers();
    const signals = [];
    const fails = [];
    const link = new P.Link({ id: "L2", RTC: FakePC, setTimeout: t.setTimeout,
      clearTimeout: t.clearTimeout, signal: (f) => { signals.push(f); return true; },
      onFail: (r) => fails.push(r) });
    link.start();
    await tick();
    made[0].gathered();
    await tick();
    link.handle({ type: "p2p_error", id: "L2", error: "too many peers" });
    link.handle({ type: "p2p_error", id: "L2", error: "again" });
    made[0].state("failed");
    assert.deepStrictEqual(fails, ["daemon: too many peers"]);
    assert.ok(signals.some((f) => f.type === "p2p_bye" && f.id === "L2"));
    // The bye says why and how far it got, for the daemon's log (claunch-0ephi.27).
    const bye = signals.find((f) => f.type === "p2p_bye");
    assert.strictEqual(bye.reason, "daemon: too many peers");
    assert.strictEqual(typeof bye.phases.offer, "number");
    assert.strictEqual(typeof bye.phases.failed, "number");
    assert.strictEqual(link.reason, "daemon: too many peers");
    assert.ok(made[0].closed);
  }
  // Gathering never completes: the cap sends the offer anyway.
  {
    const { FakePC, made } = fakeRTC();
    const t = timers();
    const signals = [];
    const link = new P.Link({ id: "L3", RTC: FakePC, setTimeout: t.setTimeout,
      clearTimeout: t.clearTimeout, signal: (f) => { signals.push(f); return true; } });
    link.start();
    await tick();
    const cap = t.pending().find((x) => x.ms === 1500);
    assert.ok(cap, "a 1500ms gathering cap");
    t.fire(cap);
    await tick();
    assert.strictEqual(signals[0].type, "p2p_offer");
    // And no channel in time: the ready timeout fails the link.
    let why = null;
    link.onFail = (r) => { why = r; };
    t.fire(t.pending().find((x) => x.ms === 15000));
    assert.strictEqual(why, "no channel in time");
    assert.ok(made[0].closed);
    const bye = signals.find((f) => f.type === "p2p_bye");
    assert.strictEqual(bye.reason, "no channel in time");
    assert.strictEqual(bye.phases.answer, undefined, "never answered: no answer phase");
  }
  // The relay went away before the offer: fail, do not wait.
  {
    const { FakePC, made } = fakeRTC();
    const t = timers();
    let why = null;
    const link = new P.Link({ id: "L4", RTC: FakePC, setTimeout: t.setTimeout,
      clearTimeout: t.clearTimeout, signal: () => false, onFail: (r) => { why = r; } });
    link.start();
    await tick();
    made[0].gathered();
    await tick();
    assert.strictEqual(why, "relay socket down");
  }
}

/* ---- 4. DirectSocket behaves as the control socket's WebSocket --------- */
function directSocket() {
  const P = loadP2P();
  const dc = new FakeDC("claunch-control", {});
  const sock = new P.DirectSocket(dc);
  assert.throws(() => sock.send("x"), /not open/, "CONNECTING throws, as a WebSocket does");
  sock._open();
  const got = [];
  sock.onmessage = (ev) => got.push(ev.data);
  sock.send("x".repeat(40000));
  assert.strictEqual(dc.sent.length, 3, "sent in fragments");
  const back = new P.Reassembler();
  let whole = null;
  for (const m of dc.sent) whole = back.feed(m) || whole;
  assert.strictEqual(whole.data.length, 40000);

  for (const part of P.encode(Uint8Array.of(9, 9))) dc.deliver(part);
  assert.ok(got[0] instanceof ArrayBuffer, "binary frames arrive as ArrayBuffer");

  // A frame the framing rejects closes the socket: nothing half-read is used.
  let code = null;
  sock.onclose = (ev) => { code = ev.code; };
  dc.onmessage({ data: new ArrayBuffer(0) });
  assert.strictEqual(code, 1006);
  assert.strictEqual(sock.readyState, 3);
  assert.ok(dc.closed);
}

/* ---- the app.js harness ------------------------------------------------ */
function build(opts = {}) {
  const P = loadP2P();
  const t = timers();
  const sockets = [];
  const links = [];
  const channelEnds = [];
  const logs = [];

  class FakeWebSocket {
    constructor(u) { this.url = u; this.readyState = 0; this.sent = []; sockets.push(this); }
    send(s) { if (this.readyState !== 1) throw new Error("not open"); this.sent.push(JSON.parse(s)); }
    close() { if (this.readyState === 3) return; this.readyState = 3; if (this.onclose) this.onclose({ code: 1000 }); }
    opened() { this.readyState = 1; if (this.onopen) this.onopen(); }
    say(f) { if (this.onmessage) this.onmessage({ data: JSON.stringify(f) }); }
    died() { this.readyState = 3; if (this.onclose) this.onclose({ code: 1006 }); }
  }
  FakeWebSocket.OPEN = 1;

  /* The Link is p2p.js's (checked above); here it is a stand-in the checks
     drive, so what is tested is app.js's use of it. */
  class FakeLink {
    constructor(o) { this.o = o; this.handled = []; this.closed = false; links.push(this); }
    start() { this.started = true; this.o.signal({ type: "p2p_offer", id: "X", sdp: "s" }); }
    handle(msg) { this.handled.push(msg); }
    // As the real Link.close(): the socket's onclose is dropped before it is
    // closed, so a page that closes the link first never hears the socket go.
    close() {
      this.closed = true;
      if (this.sock) { this.sock.onclose = null; this.sock.close(); }
    }
    // -- what the negotiation does --
    ready() {
      const dc = new FakeDC("claunch-control", {});
      const sock = new P.DirectSocket(dc);
      sock._open();
      this.dc = dc;
      this.sock = sock;
      this.o.onReady(sock, this);
      return sock;
    }
    // As the real Link: the reason and phases are on the link when onFail runs.
    fail(r, phases) { this.reason = r; this.phases = phases || { offer: 3, failed: 15000 }; this.o.onFail(r, this); }
  }
  const ClaunchP2P = { ...P, Link: FakeLink };

  const code = [
    `const BASE = ${JSON.stringify(opts.base || "/t/abc/")};`,
    `const CONTROL_BACKOFF = ${constOf("CONTROL_BACKOFF")};`,
    `const CONTROL_READ_TIMEOUT_MS = ${constOf("CONTROL_READ_TIMEOUT_MS")};`,
    `const P2P_FIRST_MS = ${constOf("P2P_FIRST_MS")};`,
    `const P2P_RETRY = ${constOf("P2P_RETRY")};`,
    "let controlSock = null;",
    "let controlTry = 0;",
    "let controlTimer = null;",
    "let controlSeq = 0;",
    // Which daemon the open socket reached, from its init (claunch-r35k1).
    // controlAdopt carries it across a P2P adopt, so the machine under test
    // reaches for it.
    "let controlBoot = null;",
    // The rest of what its init leaves behind (claunch-r35k1): controlMessage
    // reads the phase off the frame, and an adopt leaves both as they stand.
    "let controlBootRestoring = false;",
    "const controlWaiting = new Map();",
    "let p2pLink = null;",
    "let p2pConfig = null;",
    "let p2pTry = 0;",
    "let p2pTimer = null;",
    "let p2pOff = null;",
    "let p2pLastFail = null;",
    "let p2pNextAt = 0;",
    `const P2P_HISTORY_MAX = ${constOf("P2P_HISTORY_MAX")};`,
    "const p2pHistory = [];",
    `const P2P_STOP_KEY = ${constOf("P2P_STOP_KEY")};`,
    "let p2pStopped = false;",
    `const P2P_ACTION = ${constOf("P2P_ACTION")};`,
    "const controlRetired = new Set();",
    "const channelLinks = new Map();",
    ...["controlUp", "controlAbort", "openControlSocket", "controlMessage",
        "controlBootFrom", "controlClosed",
        "p2pTunnel", "p2pInit", "p2pSchedule", "p2pAttempt", "p2pNote", "p2pHistoryLine",
        "p2pSignal", "p2pFailed",
        "controlAdopt", "controlRetire", "controlRetiredMessage", "controlRetireCheck",
        "scheduleControlReopen", "ensureControlSocket", "controlRead", "controlAnswer",
        "detachText", "controlPart", "channelsCarrierGone", "p2pStatus", "p2pRender",
        "p2pRemember", "p2pStop", "p2pStart", "p2pRetry", "p2pActions",
        "p2pMenuToggle", "p2pMenuFill"].map(slice),
    "let latencyStarts = 0;",
    "function latencyStart() { latencyStarts++; }",
    "function latencyStop() {}",
    "function latencyPong() {}",
    "function channelBinary() {}",
    "function channelFrame() {}",
    "return { ensureControlSocket, controlRead, controlUp, channelLinks,"
    + " get sock() { return controlSock; }, get link() { return p2pLink; },"
    + " get p2pTry() { return p2pTry; }, get controlTry() { return controlTry; },"
    + " get latencyStarts() { return latencyStarts; },"
    + " get stopped() { return p2pStopped; },"
    + " p2pStop, p2pStart, p2pRetry, actions: () => p2pActions(p2pStatus()),"
    + " retired: () => controlRetired.size, waiting: () => controlWaiting.size,"
    + " history: () => p2pHistory.map(p2pHistoryLine) };",
  ].join("\n");

  // The badge beside the latency one: what p2pRender writes.
  const badge = {
    textContent: "", title: "", className: "badge hidden",
    classList: { add: (c) => { if (!badge.className.split(" ").includes(c)) badge.className += " " + c; } },
    get hidden() { return badge.className.split(" ").includes("hidden"); },
  };

  const make = new Function(
    "WebSocket", "RTCPeerConnection", "globalThis", "url", "location",
    "setTimeout", "clearTimeout", "console", "$", code);
  const app = make(
    FakeWebSocket,
    opts.noRTC ? undefined : function RTCPeerConnection() {},
    { ClaunchP2P },
    (p) => p,
    { protocol: "https:", host: "relay.example" },
    t.setTimeout, t.clearTimeout,
    { info: (m) => logs.push(m) },
    (id) => (id === "p2p-badge" ? badge : null));
  return { app, t, sockets, links, channelEnds, logs, badge };
}

const INIT = { type: "init", p2p: { stun: ["stun:stun.example:3478"] } };

/* Relay socket up, the daemon's init offers P2P, the first try fires. */
function relayWithLink(opts) {
  const h = build(opts);
  h.app.ensureControlSocket();
  const relay = h.sockets[0];
  relay.opened();
  relay.say(INIT);
  const first = h.t.pending().find((x) => x.ms === 1000);
  assert.ok(first, "the first try waits P2P_FIRST_MS");
  h.t.fire(first);
  return { ...h, relay };
}

/* ---- 5. when to try ---------------------------------------------------- */
function whenToTry() {
  // Through the tunnel with the daemon offering: one link, signalled on the relay.
  const h = relayWithLink();
  assert.strictEqual(h.links.length, 1);
  assert.deepStrictEqual(h.links[0].o.stun, ["stun:stun.example:3478"]);
  assert.strictEqual(h.relay.sent[0].type, "p2p_offer", "signalling rides the relay socket");
  // A second init (the relay reconnecting) does not start a second link.
  h.relay.say(INIT);
  assert.strictEqual(h.t.pending().filter((x) => x.ms === 1000).length, 0);
  assert.strictEqual(h.links.length, 1);
  // Answers go to the link.
  h.relay.say({ type: "p2p_answer", id: "X", sdp: "a", nonce: "n" });
  assert.strictEqual(h.links[0].handled[0].type, "p2p_answer");

  // The page reached directly (not /t/<name>/): the relay is not on the path.
  for (const opts of [{ base: "/" }, { noRTC: true }]) {
    const d = build(opts);
    d.app.ensureControlSocket();
    d.sockets[0].opened();
    d.sockets[0].say(INIT);
    assert.strictEqual(d.t.pending().filter((x) => x.ms === 1000).length, 0,
      "no try: " + JSON.stringify(opts));
  }
  // The daemon without aiortc: its init has no p2p block.
  const n = build();
  n.app.ensureControlSocket();
  n.sockets[0].opened();
  n.sockets[0].say({ type: "init" });
  assert.strictEqual(n.t.pending().filter((x) => x.ms === 1000).length, 0);
}

/* ---- 6. moving onto the channel ---------------------------------------- */
async function adoptKeepsReads() {
  const h = relayWithLink();
  // A read already on the relay, and a terminal attached to it.
  const reading = h.app.controlRead(["/api/sessions"]);
  const readId = h.relay.sent[h.relay.sent.length - 1].id;
  const ends = [];
  h.app.channelLinks.set(1, { _ended: (code) => ends.push(code) });

  const direct = h.links[0].ready();
  assert.strictEqual(h.app.sock, direct, "the DataChannel is the control socket");
  assert.deepStrictEqual(ends, [1006], "terminals reattach on the new road");
  assert.strictEqual(h.app.latencyStarts, 2, "the badge restarts on the new road");
  assert.strictEqual(h.app.retired(), 1);
  assert.notStrictEqual(h.relay.readyState, 3, "the relay stays until its read is answered");

  // New reads ride the channel.
  const next = h.app.controlRead(["/api/cflow"]);
  const onDc = JSON.parse(text(h.links[0].dc.sent[0].subarray(1)));
  assert.strictEqual(onDc.type, "read");

  // The relay's read is answered where it was asked, in parts with acks.
  h.relay.say({ type: "read_part", id: readId, seq: 0, more: true, data: '{"type":"read_result",' });
  h.relay.say({ type: "read_part", id: readId, seq: 1, more: false,
    data: `"id":${readId},"answers":{"/api/sessions":[7]},"errors":{}}` });
  assert.deepStrictEqual((await reading).answers, { "/api/sessions": [7] });
  assert.ok(h.relay.sent.some((f) => f.type === "read_ack" && f.seq === 1), "parts acked on the relay");
  assert.strictEqual(h.relay.readyState, 3, "retired relay closed once nothing waits on it");
  assert.strictEqual(h.app.retired(), 0);
  assert.strictEqual(h.app.sock, direct, "closing the retired relay changes nothing");

  // Parts and acks over the DataChannel too.
  for (const f of [
    { type: "read_part", id: onDc.id, seq: 0, more: true, data: '{"type":"read_result",' },
    { type: "read_part", id: onDc.id, seq: 1, more: false,
      data: `"id":${onDc.id},"answers":{"/api/cflow":1},"errors":{}}` },
  ]) for (const part of loadP2P().encode(JSON.stringify(f))) h.links[0].dc.deliver(part);
  assert.deepStrictEqual((await next).answers, { "/api/cflow": 1 });
  const acks = h.links[0].dc.sent.slice(1).map((m) => JSON.parse(text(m.subarray(1))));
  assert.deepStrictEqual(acks.map((a) => [a.type, a.seq]), [["read_ack", 0], ["read_ack", 1]]);

  // A frame from the retired relay that is not a read answer counts for nothing.
  h.relay.say({ type: "pong" });
  assert.strictEqual(h.app.sock, direct);
}

/* ---- 7. the channel closes mid-read and mid-keystroke ------------------ */
async function fallbackWhenChannelCloses() {
  const h = relayWithLink();
  const direct = h.links[0].ready();
  h.relay.say({ type: "noop" });            // retired and idle: already closed
  assert.strictEqual(h.relay.readyState, 3);

  const reading = h.app.controlRead(["/api/sessions"]);
  const typed = [];
  h.app.channelLinks.set(2, { _ended: (code) => typed.push(code) });
  const socketsBefore = h.sockets.length;

  h.links[0].dc.close();                    // the DataChannel goes
  await assert.rejects(reading, /control socket closed/, "the read is handed back for HTTP");
  assert.deepStrictEqual(typed, [1006], "a terminal mid-keystroke gets its 1006 and queues");
  assert.strictEqual(h.app.sock, null);
  assert.strictEqual(h.app.link, null);
  assert.strictEqual(h.app.p2pTry, 1);
  assert.ok(h.logs.some((m) => /relay continues/.test(m)));

  // Straight back to the relay: the first reopen, no backoff owed.
  assert.strictEqual(h.app.controlTry, 1, "the reopen took the first backoff step");
  const reopen = h.t.pending().find((x) => x.ms === JSON.parse(constOf("CONTROL_BACKOFF").replace(/\s+/g, ""))[0]);
  assert.ok(reopen, "the relay reopen is scheduled at the first backoff");
  h.t.fire(reopen);
  assert.strictEqual(h.sockets.length, socketsBefore + 1);
  const relay2 = h.sockets[h.sockets.length - 1];
  relay2.opened();
  assert.strictEqual(h.app.sock, relay2);
  assert.strictEqual(direct.readyState, 3);

  // The next P2P try waits its backoff, not P2P_FIRST_MS.
  relay2.say(INIT);
  const retry = h.t.pending().filter((x) => x.ms === 10000);
  assert.strictEqual(retry.length, 1, "the retry after a failure is P2P_RETRY[0]");
  assert.strictEqual(h.t.pending().filter((x) => x.ms === 1000).length, 0);
}

/* ---- 8. a failed negotiation leaves the relay alone -------------------- */
function failedNegotiation() {
  const h = relayWithLink();
  const reading = h.app.controlRead(["/api/sessions"]);
  h.links[0].fail("ice failed");
  assert.strictEqual(h.app.sock, h.relay, "still on the relay");
  assert.strictEqual(h.relay.readyState, 1);
  assert.strictEqual(h.app.waiting(), 1, "the relay's read is untouched");
  assert.ok(h.links[0].closed);
  assert.strictEqual(h.app.p2pTry, 1);
  const retries = h.t.pending().filter((x) => x.ms === 10000);
  assert.strictEqual(retries.length, 1);
  h.t.fire(retries[0]);
  assert.strictEqual(h.links.length, 2, "tried again after its backoff");
  // The second fails too: the wait doubles.
  h.links[1].fail("again");
  assert.strictEqual(h.t.pending().filter((x) => x.ms === 20000).length, 1);
  reading.catch(() => {});

  // A link that becomes ready after the relay it signalled on is gone is
  // closed, not adopted: there is nothing to retire and a new relay owns
  // the page.
  const g = relayWithLink();
  const stale = g.links[0];
  g.relay.died();
  const sock = stale.ready();
  assert.ok(stale.closed, "a late link is closed");
  assert.notStrictEqual(g.app.sock, sock);
}

/* ---- 9. the badge does not split a road the relay is not on ------------ */
function badgeSplitOff() {
  const code = [
    "let latencySamples = [600];",
    "let latencyDaemon = 5;",
    "let latencyVia = null;",
    slice("latencyTunnelSides"),
    "return { sides: latencyTunnelSides, set via(v) { latencyVia = v; } };",
  ].join("\n");
  const l = new Function(code)();
  const relay = { ms: 400, stalled: false };
  assert.deepStrictEqual(l.sides({ stalled: false }, relay),
    { total: 600, daemonSide: 405, browserSide: 195 });
  l.via = "p2p";
  assert.strictEqual(l.sides({ stalled: false }, relay), null,
    "over a DataChannel the relay's round trip is not subtracted");
  // And the pong is what sets it: only a pong the daemon marked.
  assert.match(slice("latencyPong"), /msg\.via === "p2p" \? "p2p" : null/);
}

/* ---- 11. the browser's own timers (claunch-k1z4z) ----------------------
   window.setTimeout called on another object throws "Illegal invocation";
   Node's does not, so every other check here passes its own timers. This
   one loads p2p.js with timers that refuse a foreign `this`, as a browser's
   do, and builds the Link without timer options -- the way app.js builds
   it. Before the fix start() threw before the offer and onFail was never
   called: the badge sat on "connecting" and nothing retried. */
async function browserTimers() {
  const strict = (fn) => function (...a) {
    if (this !== undefined && this !== globalThis) throw new TypeError("Illegal invocation");
    return fn(...a);
  };
  const g = {};
  new Function("globalThis", "setTimeout", "clearTimeout", p2pSrc)(
    g, strict(setTimeout), strict(clearTimeout));
  const { FakePC } = fakeRTC();

  // The offer goes out.
  const sent = [];
  const fails = [];
  const link = new g.ClaunchP2P.Link({
    RTC: FakePC, stun: [], signal: (f) => { sent.push(f); return true; },
    onFail: (r) => fails.push(r), gatherCapMs: 1,
  });
  await link.start();
  assert.deepStrictEqual(fails, [], "no failure on the way to the offer");
  assert.strictEqual(sent[0] && sent[0].type, "p2p_offer", "the offer was signalled");

  // And a failure reaches onFail (it cleared the browser timer on the way).
  link.fail("test");
  assert.deepStrictEqual(fails, ["test"]);

  // An offer that cannot be made fails through onFail too.
  class Broken extends FakePC { async createOffer() { throw new Error("no offer"); } }
  const bad = [];
  await new g.ClaunchP2P.Link({ RTC: Broken, signal: () => true, onFail: (r) => bad.push(r) }).start();
  assert.deepStrictEqual(bad, ["offer failed: no offer"]);
}

/* ---- 12. the badge menu: stop, start, retry (claunch-k1z4z) ------------ */
function badgeControls() {
  const live = (h, ms) => h.t.pending().filter((x) => x.ms === ms);

  // Connecting: retry and stop on offer.
  const h = relayWithLink();
  assert.deepStrictEqual(h.app.actions(), ["retry", "stop"]);

  // Retry restarts a negotiation that is taking too long.
  h.app.p2pRetry();
  assert.ok(h.links[0].closed, "the slow negotiation is dropped");
  assert.strictEqual(h.links.length, 2, "and a new one starts at once");
  assert.strictEqual(h.badge.textContent, "connecting");

  // Stop: the negotiation is dropped, nothing is scheduled, the badge says so.
  h.app.p2pStop();
  assert.ok(h.links[1].closed);
  assert.strictEqual(h.app.link, null);
  assert.strictEqual(h.app.stopped, true);
  assert.strictEqual(h.badge.textContent, "off");
  assert.match(h.badge.title, /stopped from this page/);
  assert.deepStrictEqual(h.app.actions(), ["start"]);
  for (const ms of [1000, 10000, 20000]) assert.strictEqual(live(h, ms).length, 0, "no retry at " + ms);
  // A late failure of the dropped link, and the relay reconnecting, start nothing.
  h.links[1].fail("late");
  h.relay.say(INIT);
  assert.strictEqual(h.links.length, 2);
  assert.strictEqual(live(h, 1000).length + live(h, 10000).length, 0);
  assert.strictEqual(h.app.sock, h.relay, "the page stays on the relay");

  // Start: a try at once, counters reset.
  h.app.p2pStart();
  assert.strictEqual(h.app.stopped, false);
  assert.strictEqual(h.links.length, 3);
  assert.strictEqual(h.badge.textContent, "connecting");

  // Relay after a failure: retry skips the backoff wait.
  h.links[2].fail("ice failed");
  assert.strictEqual(h.badge.textContent, "relay");
  assert.deepStrictEqual(h.app.actions(), ["retry", "stop"]);
  const waiting = live(h, 10000);
  assert.strictEqual(waiting.length, 1);
  h.app.p2pRetry();
  assert.ok(waiting[0].cancelled, "the backoff wait is cancelled");
  assert.strictEqual(h.links.length, 4, "the try happens now");

  // On P2P: stop closes the channel and the page falls back to the relay
  // without a retry scheduled.
  const direct = h.links[3].ready();
  assert.strictEqual(h.app.sock, direct);
  assert.deepStrictEqual(h.app.actions(), ["stop"]);
  const before = h.sockets.length;
  h.app.p2pStop();
  assert.strictEqual(direct.readyState, 3, "the DataChannel socket is closed");
  assert.strictEqual(h.app.sock, null, "the control socket goes the way a dropped channel does");
  assert.ok(h.links[3].closed, "the live link is closed too");
  assert.strictEqual(live(h, 10000).length, 0, "no P2P retry after a stop");
  const reopen = h.t.pending().find((x) => x.ms === JSON.parse(constOf("CONTROL_BACKOFF").replace(/\s+/g, ""))[0]);
  h.t.fire(reopen);
  assert.strictEqual(h.sockets.length, before + 1, "the relay reopens");
  const relay2 = h.sockets[h.sockets.length - 1];
  relay2.opened();
  relay2.say(INIT);
  assert.strictEqual(live(h, 1000).length + live(h, 10000).length, 0, "still stopped after the reopen");
  assert.strictEqual(h.badge.textContent, "off");

  // Where P2P cannot run, the menu offers nothing.
  const o = build({ noRTC: true });
  o.app.ensureControlSocket();
  o.sockets[0].opened();
  o.sockets[0].say(INIT);
  assert.deepStrictEqual(o.app.actions(), []);
  o.app.p2pRetry();
  o.app.p2pStart();
  assert.strictEqual(o.links.length, 0, "start does nothing without RTCPeerConnection");
  assert.strictEqual(o.badge.textContent, "off");
}

/* ---- 10. the badge says which road, and why ---------------------------- */
function badgeStates() {
  // Before the daemon's init there is nothing to say.
  const h = build();
  h.app.ensureControlSocket();
  h.sockets[0].opened();
  assert.ok(h.badge.hidden, "hidden until the init says whether P2P is on offer");

  // Offered: relay, with the first try's time; then connecting while in flight.
  h.sockets[0].say(INIT);
  assert.strictEqual(h.badge.textContent, "relay");
  assert.match(h.badge.title, /^on the relay; P2P next try at /);
  assert.ok(!h.badge.hidden);
  h.t.fire(h.t.pending().find((x) => x.ms === 1000));
  assert.strictEqual(h.badge.textContent, "connecting");
  assert.strictEqual(h.badge.className, "badge p2p-connecting");

  // Failed: relay, the reason, how many tries, and when the next one is.
  h.links[0].fail("ice failed");
  assert.strictEqual(h.badge.textContent, "relay");
  assert.strictEqual(h.badge.className, "badge p2p-relay");
  assert.match(h.badge.title, /^P2P not in use: ice failed \(1 failed try\); next try at /);
  h.t.fire(h.t.pending().find((x) => x.ms === 10000));
  h.links[1].answer = { nat: "sequential base 10400", predicted: 16, answer_ms: 900 };
  h.links[1].fail("no answer in 15s", { offer: 2, answer: 950, failed: 15000 });
  assert.match(h.badge.title, /no answer in 15s \(2 failed tries\)/);
  // The menu lists the attempts, newest first, with where each stopped and
  // the daemon's side of it (claunch-0ephi.27).
  const hist = h.app.history();
  assert.strictEqual(hist.length, 2);
  assert.match(hist[0], /failed: no answer in 15s -- offer 2ms, answer 950ms, failed 15000ms; daemon NAT sequential base 10400, 16 predicted port\(s\)$/);
  assert.match(hist[1], /failed: ice failed -- offer 3ms, failed 15000ms; no answer from the daemon$/);

  // On the channel: P2P; the failure is forgotten.
  h.t.fire(h.t.pending().find((x) => x.ms === 20000));
  h.links[2].ready();
  assert.match(h.app.history()[0], / connected -- /);
  assert.strictEqual(h.badge.textContent, "P2P");
  assert.strictEqual(h.badge.className, "badge p2p-on");
  assert.match(h.badge.title, /DataChannel/);

  // The channel closes: back to relay, with that as the reason.
  h.links[2].dc.close();
  assert.strictEqual(h.badge.textContent, "relay");
  assert.match(h.badge.title, /^P2P not in use: channel closed \(1 failed try\); next try at /);

  // Off, each with its reason.
  const offs = [
    [{}, { type: "init" }, /aiortc is not installed there, or daemon\.p2p_enabled is false/],
    [{ noRTC: true }, INIT, /this browser has no RTCPeerConnection/],
  ];
  for (const [opts, init, why] of offs) {
    const o = build(opts);
    o.app.ensureControlSocket();
    o.sockets[0].opened();
    o.sockets[0].say(init);
    assert.strictEqual(o.badge.textContent, "off", JSON.stringify(opts));
    assert.strictEqual(o.badge.className, "badge p2p-off");
    assert.match(o.badge.title, /^P2P not tried: /);
    assert.match(o.badge.title, why);
  }

  // A page reached directly: nothing new, whatever the daemon offers.
  const d = build({ base: "/" });
  d.app.ensureControlSocket();
  d.sockets[0].opened();
  d.sockets[0].say(INIT);
  assert.ok(d.badge.hidden, "no P2P badge on a direct page");
  assert.strictEqual(d.badge.textContent, "");
}

(async () => {
  framingRoundTrip();
  await linkNegotiates();
  await linkFails();
  directSocket();
  whenToTry();
  await adoptKeepsReads();
  await fallbackWhenChannelCloses();
  failedNegotiation();
  badgeSplitOff();
  badgeStates();
  await browserTimers();
  badgeControls();
  console.log("p2p_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
