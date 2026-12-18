// The remote terminal's dashboard surface (claunch-supqt,
// docs/remote-terminal.md): the decision verbs the notice card posts (four on
// a request, each with its expiry; two on an enrolment), the session panel's
// #term-remote line (its request and grant rows, the "pool lease in progress"
// mark, hidden with no rows) and terminalPost, whose refusal is a page notice
// and the line's error. Slices the two blocks out of app.js.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const src = fs.readFileSync(path.join(__dirname, "../../src/claude_launcher/web/static/app.js"), "utf8");
function block(start, end) {
  const from = src.indexOf(start);
  const to = src.indexOf(end, from);
  assert(from > 0 && to > from, `${start} block is in app.js`);
  return src.slice(from, to);
}
const line = block("/* ---- remote terminal line (#term-remote", "/* ---- keep-warm");
const gate = block("const TERMINAL_EXPIRIES = [", "async function refreshTerminalGate()");

class Node {
  constructor(tag, cls, text) {
    this.tag = tag;
    this.className = cls || "";
    this.textContent = text === undefined || text === null ? "" : String(text);
    this.children = [];
    this.dataset = {};
    this.listeners = {};
    this.title = "";
    this.disabled = false;
    const self = this;
    this.classList = {
      add(c) { if (!self.has(c)) self.className = `${self.className} ${c}`.trim(); },
      remove(c) { self.className = self.className.split(/\s+/).filter((x) => x !== c).join(" "); },
      contains(c) { return self.has(c); },
    };
  }
  has(c) { return this.className.split(/\s+/).includes(c); }
  appendChild(n) { this.children.push(n); return n; }
  set innerHTML(v) { assert.strictEqual(v, ""); this.children = []; }
  addEventListener(kind, fn) { this.listeners[kind] = fn; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  text() { return this.textContent + this.children.map((c) => c.text()).join(""); }
  find(cls) { return this.all().filter((n) => n.has(cls)); }
}

function build(respond) {
  const box = new Node("div", "hidden");
  const posts = [], notices = [];
  const ctx = {
    el: (tag, cls, text) => new Node(tag, cls, text),
    $: (id) => (id === "term-remote" ? box : null),
    api: async (p, opts) => {
      if (opts && opts.method === "POST") posts.push({ path: p, body: JSON.parse(opts.body) });
      return respond(p, opts);
    },
    notify: (title, sub, opts) => notices.push({ title, sub, opts }),
    refitSoon: () => {},
    gateSessionLink: (name) => new Node("a", "session-link", name),
    currentName: "s1",
    currentPage: "terminal",
    Date, Set, JSON, String, Number, isNaN, encodeURIComponent,
  };
  vm.createContext(ctx);
  vm.runInContext(gate + line + "\nthis.render = renderTermRemote; this.refresh = refreshTermRemote;" +
    " this.post = terminalPost; this.verbs = terminalGateVerbs; this.act = termRemoteAct;" +
    " this.expiries = TERMINAL_EXPIRIES; this.records = terminalGateRecords;", ctx);
  return { ctx, box, posts, notices };
}

// Values made inside the vm context have its own prototypes: compare plain copies.
const plain = (x) => JSON.parse(JSON.stringify(x));
const same = (a, b, m) => assert.deepStrictEqual(plain(a), plain(b), m);
const ok = (doc) => async () => ({ ok: true, status: 200, json: async () => doc });
const refusal = { ok: false, status: 403, json: async () => ({ error: "approvals only from the dashboard", code: "dashboard_only" }) };

(async () => {
  // ---- the card's verbs: paths and expiries --------------------------- //
  const t = build(ok({}));
  const req = t.ctx.verbs({ kind: "request", id: "tr 1" });
  same(req.map((v) => [v[0], v[3], v[4]]), [
    ["1 hour", "/api/terminal-requests/tr%201/approve", { expiry: "1h" }],
    ["until session ends", "/api/terminal-requests/tr%201/approve", { expiry: "session" }],
    ["no limit", "/api/terminal-requests/tr%201/approve", { expiry: "forever" }],
    ["Reject", "/api/terminal-requests/tr%201/reject", null],
  ]);
  const enrol = t.ctx.verbs({ kind: "enrol", id: "t-1" });
  same(enrol.map((v) => [v[0], v[3], v[4]]), [
    ["Approve", "/api/terminals/t-1/approve", null],
    ["Reject", "/api/terminals/t-1/reject", null],
  ]);
  const recs = t.ctx.records({ requests: [{ id: "tr-1", status: "pending" }],
    terminals: [{ terminal_id: "t-1", status: "pending" }] });
  same(recs.map((r) => [r.kind, r.id]), [["request", "tr-1"], ["enrol", "t-1"]]);

  // ---- terminalPost: taken, refused, unreachable ---------------------- //
  assert.strictEqual(await t.ctx.post("/api/x", { expiry: "1h" }), "");
  same(t.posts[0], { path: "/api/x", body: { expiry: "1h" } });
  assert.strictEqual(t.notices.length, 0, "a decision the daemon took is no notice");
  const r = build(async () => refusal);
  assert.strictEqual(await r.ctx.post("/api/x"), "terminal: approvals only from the dashboard");
  assert.strictEqual(r.notices.length, 1);
  assert.strictEqual(r.notices[0].title, "terminal: refused");
  assert.strictEqual(r.notices[0].sub, "approvals only from the dashboard");
  assert.strictEqual(r.notices[0].opts.kind, "warn");
  const down = build(async () => { throw new Error("down"); });
  assert.strictEqual(await down.ctx.post("/api/x"), "terminal: could not reach the daemon");

  // ---- #term-remote: rows, lease mark, hidden --------------------------- //
  const rows = [
    { kind: "request", id: "tr-1", terminal: "pc1", reason: "lfs check" },
    { kind: "grant", id: "tg-1", terminal: "pc2", online: true, expiry: "session",
      running: 1, pool_lease_active: true },
    { kind: "grant", id: "tg-2", terminal: "pc3", online: false, expiry: "forever",
      before_forever: "1h" },
    { kind: "grant", id: "tg-3", terminal: "pc4", online: true, expiry: "1h",
      expires_at_iso: "2026-12-18T06:00:00+00:00" },
  ];
  const v = build(ok({ session: "s1", rows }));
  await v.ctx.refresh();
  assert(!v.box.has("hidden"), "the line shows while the session has rows");
  const lines = v.box.find("tr-line");
  same(lines.map((n) => n.className),
    ["tr-line tr-request", "tr-line tr-grant", "tr-line tr-grant", "tr-line tr-grant"]);
  assert(lines[0].text().includes("waiting for your approval") && lines[0].text().includes("lfs check"));
  same(lines[0].find("wf-btn").map((b) => b.textContent),
    ["1 hour", "until session ends", "no limit", "Reject"]);
  assert(lines[1].text().includes("until this session ends") && lines[1].text().includes("1 running"));
  same(lines[1].find("tr-lease").map((n) => n.textContent), ["pool lease in progress"]);
  assert.strictEqual(lines[2].find("tr-lease").length, 0, "no lease, no mark");
  assert(lines[2].text().includes("terminal offline") && lines[2].text().includes("no time limit"));
  // Grant verbs (th-f92092): Extend only on an hour grant, Forever on or off.
  same(lines[1].find("wf-btn").map((b) => b.textContent), ["Forever on", "Revoke"]);
  same(lines[2].find("wf-btn").map((b) => b.textContent), ["Forever off", "Revoke"]);
  same(lines[3].find("wf-btn").map((b) => b.textContent), ["Extend 1h", "Forever on", "Revoke"]);

  // A button posts the verb with its expiry.
  await lines[0].find("wf-btn")[1].listeners.click();
  same(v.posts.at(-1), { path: "/api/terminal-requests/tr-1/approve", body: { expiry: "session" } });
  await v.box.find("tr-line")[1].find("wf-btn")[0].listeners.click();
  same(v.posts.at(-1), { path: "/api/terminal-grants/tg-1/extend", body: { expiry: "forever" } });
  await v.box.find("tr-line")[1].find("wf-btn")[1].listeners.click();
  same(v.posts.at(-1), { path: "/api/terminal-grants/tg-1/revoke", body: {} });
  await v.box.find("tr-line")[2].find("wf-btn")[0].listeners.click();
  same(v.posts.at(-1), { path: "/api/terminal-grants/tg-2/extend", body: { expiry: "1h" } });
  await v.box.find("tr-line")[3].find("wf-btn")[0].listeners.click();
  same(v.posts.at(-1), { path: "/api/terminal-grants/tg-3/extend", body: { expiry: "1h" } });

  // A refused decision is shown on the line as well as a notice.
  let refuse = false;
  const e = build(async (p, opts) => (opts && opts.method === "POST" && refuse ? refusal
    : { ok: true, status: 200, json: async () => ({ session: "s1", rows: [rows[0]] }) }));
  await e.ctx.refresh();
  refuse = true;
  await e.box.find("tr-line")[0].find("wf-btn")[0].listeners.click();
  assert.strictEqual(e.notices.length, 1);
  same(e.box.find("tr-error").map((n) => n.textContent),
    ["terminal: approvals only from the dashboard"]);

  // No rows, another session's read, another page, an older daemon: hidden.
  const none = build(ok({ session: "s1", rows: [] }));
  await none.ctx.refresh();
  assert(none.box.has("hidden") && none.box.children.length === 0);
  const other = build(ok({ session: "s2", rows }));
  await other.ctx.refresh();
  assert(other.box.has("hidden"), "a previous session's read is not drawn");
  const page = build(ok({ session: "s1", rows }));
  page.ctx.currentPage = "board";
  await page.ctx.refresh();
  assert(page.box.has("hidden"));
  const old = build(async () => ({ ok: false, status: 404, json: async () => ({}) }));
  await old.ctx.refresh();
  assert(old.box.has("hidden"));
  console.log("termremote_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
