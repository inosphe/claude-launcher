// The Terminals page (#/terminals, terminals-page.js, claunch-supqt.2): the
// model it draws from /api/terminals and /api/terminal-audit, the buttons each
// row carries and the person's routes they post to, the empty-list how-to,
// the menu badge's count, and the page's wiring in index.html and app.js.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const staticDir = path.join(__dirname, "../../src/claude_launcher/web/static");
const src = fs.readFileSync(path.join(staticDir, "terminals-page.js"), "utf8");
const html = fs.readFileSync(path.join(staticDir, "index.html"), "utf8");
const app = fs.readFileSync(path.join(staticDir, "app.js"), "utf8");

class Node {
  constructor(tag) {
    this.tag = tag;
    this.className = "";
    this.textContent = "";
    this.title = "";
    this.disabled = false;
    this.children = [];
    this.listeners = {};
  }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...c) { this.children = c; }
  addEventListener(ev, fn) { this.listeners[ev] = fn; }
  all() { return [this].concat(...this.children.map((c) => c.all())); }
  text() { return this.textContent + this.children.map((c) => c.text()).join(" "); }
}

// Arrays made in the page's vm context are not this realm's: compare as data.
const plain = (v) => JSON.parse(JSON.stringify(v));
const eq = (a, b, msg) => assert.deepStrictEqual(plain(a), plain(b), msg);

const EXPIRIES = [["1h", "1 hour", "t1"], ["session", "until session ends", "t2"],
  ["forever", "no limit", "t3"]];

function boot(answers) {
  const root = new Node("div");
  const calls = [];
  const posts = [];
  const badges = [];
  const ctx = vm.createContext({
    Date, JSON, Promise, Number, String, Set, Error,
    console: { warn() {}, log() {}, error() {} },
    setInterval: () => 1, clearInterval: () => {},
    document: {
      getElementById: (id) => (id === "terminals-view" ? root : null),
      createElement: (tag) => new Node(tag),
    },
    fetch: () => { throw new Error("the page must read through api()"); },
  });
  ctx.globalThis = ctx;
  vm.runInContext(src, ctx);
  const P = ctx.TerminalsPage;
  P.create({
    api: (p) => {
      calls.push(String(p));
      const key = String(p).split("?")[0];
      const body = answers[key];
      const ok = body !== undefined && !(body instanceof Error);
      return Promise.resolve({
        ok, status: ok ? 200 : 403,
        json: async () => (ok ? body : { error: body ? body.message : "no route" }),
      });
    },
    post: async (p, b) => { posts.push([p, b]); return ""; },
    expiries: () => EXPIRIES,
    badge: (n) => badges.push(n),
    grantVerbs: (g) => [["Forever on", "approve", "t", `/api/terminal-grants/${g.id}/extend`,
      { expiry: "forever" }], ["Revoke", "clear", "t", `/api/terminal-grants/${g.id}/revoke`, null]],
  });
  return { P, root, calls, posts, badges };
}

const LIST = {
  terminals: [
    { terminal_id: "t-2", name: "old", status: "revoked", platform: { os: "linux" }, running: [] },
    { terminal_id: "t-1", name: "horde-uba-2", status: "approved", online: true,
      last_heartbeat_at: "2026-12-18T05:14:29+00:00", pool_lease_active: true,
      platform: { os: "windows", release: "2022Server", arch: "amd64" }, running: ["j1", "j2"] },
    { terminal_id: "t-3", name: "new-pc", status: "pending", platform: { os: "macos" }, running: [] },
  ],
  requests: [
    { id: "tr-1", session: "s1", terminal: "horde-uba-2", status: "pending", reason: "lfs" },
    { id: "tr-0", session: "s0", terminal: "horde-uba-2", status: "rejected" },
  ],
  grants: [{ id: "tg-1", session: "s2", terminal: "horde-uba-2", expiry: "forever", state: "active" }],
};
const AUDIT = {
  active: [{ job_id: "j2", session: "s2", terminal: "horde-uba-2", command: "git lfs ls-files",
    state: "running", exit_code: null }],
  ended: [{ job_id: "j1", session: "s2", terminal: "horde-uba-2", command: "hostname",
    state: "done", exit_code: 0, output_head: "HORDE" }],
  truncated: false,
};

(async () => {
  // ---- the model ---------------------------------------------------------
  {
    const { P } = boot({});
    const m = P.buildModel(LIST, AUDIT);
    eq(m.terminals.map((t) => t.name), ["new-pc", "horde-uba-2", "old"],
      "pending first, then approved, then ended");
    const t = m.terminals[1];
    assert.strictEqual(t.os, "windows 2022Server amd64");
    assert.strictEqual(t.running, 2);
    assert.strictEqual(t.lease, true);
    eq(m.requests.map((r) => r.id), ["tr-1"], "only pending requests wait");
    eq(m.grants.map((g) => g.id), ["tg-1"]);
    eq(m.jobs.map((j) => j.id), ["j2", "j1"], "running jobs, then the log");
    assert.strictEqual(m.waiting, 2, "one enrolment and one request wait");
    assert.strictEqual(P.waitingCount(LIST), 2);
    assert.strictEqual(P.buildModel({}, null).empty, true);
  }

  // ---- the buttons and their routes --------------------------------------
  {
    const { P } = boot({});
    const pend = P.terminalVerbs({ terminal_id: "t-3", status: "pending" });
    eq(pend.map((v) => [v[0], v[3]]), [
      ["Approve", "/api/terminals/t-3/approve"], ["Reject", "/api/terminals/t-3/reject"]]);
    const live = P.terminalVerbs({ terminal_id: "t-1", status: "approved" });
    eq(live.map((v) => [v[0], v[3]]), [["Revoke", "/api/terminals/t-1/revoke"]]);
    eq(P.terminalVerbs({ terminal_id: "t-2", status: "revoked" }), []);
    const req = P.requestVerbs({ id: "tr-1" }, EXPIRIES);
    eq(JSON.parse(JSON.stringify(req.map((v) => [v[3], v[4]]))), [
      ["/api/terminal-requests/tr-1/approve", { expiry: "1h" }],
      ["/api/terminal-requests/tr-1/approve", { expiry: "session" }],
      ["/api/terminal-requests/tr-1/approve", { expiry: "forever" }],
      ["/api/terminal-requests/tr-1/reject", null]]);
    eq(P.grantVerbs({ id: "tg-1" }).map((v) => v[3]),
      ["/api/terminal-grants/tg-1/extend", "/api/terminal-grants/tg-1/revoke"],
      "a grant's buttons are app.js's terminalGrantVerbs, as on the #term-remote line");
  }

  // ---- a drawn page: reads, buttons, badge -------------------------------
  {
    const b = boot({ "/api/terminals": LIST, "/api/terminal-audit": AUDIT });
    await b.P.refresh();
    eq(b.calls, ["/api/terminals", "/api/terminal-audit?limit=50"]);
    eq(b.badges, [2]);
    const text = b.root.text();
    for (const want of ["horde-uba-2", "lease in progress", "git lfs ls-files", "until session ends"]) {
      assert.ok(text.includes(want), `the page shows ${want}`);
    }
    const buttons = b.root.all().filter((n) => n.tag === "button");
    const approve = buttons.find((n) => n.textContent === "Approve");
    approve.listeners.click();
    await new Promise((r) => setTimeout(r, 0));
    assert.ok(buttons.some((n) => n.textContent === "Forever on"),
      "the grant row carries the extend verbs");
    eq(b.posts[0][0], "/api/terminals/t-3/approve", "Approve posts the person's route");
  }

  // ---- empty list and a refused history read ------------------------------
  {
    const b = boot({ "/api/terminals": { terminals: [], requests: [], grants: [] },
      "/api/terminal-audit": new Error("terminal command history is read only from the dashboard") });
    await b.P.refresh();
    const text = b.root.text();
    assert.ok(text.includes("claunch terminal add-daemon"), "the how-to shows with no terminal");
    assert.ok(text.includes("claunch terminal run"));
    assert.ok(text.includes("history: terminal command history"), "the refusal is shown");
    eq(b.badges, [0]);
  }

  // ---- wiring -------------------------------------------------------------
  assert.ok(/<a href="#\/terminals" data-page="terminals">[^\n]*id="terminals-nav-badge"/.test(html),
    "the menu entry carries its badge");
  assert.ok(html.includes('<div id="terminals-view" class="hidden"></div>'));
  assert.ok(html.includes('<script src="static/terminals-page.js"></script>'));
  assert.ok(html.indexOf("static/terminals-page.js") < html.indexOf("static/app.js"),
    "the module loads before app.js hands it its hooks");
  assert.ok(app.includes('terminals: "terminals-view",'));
  assert.ok(app.includes('if (parts[0] === "terminals") return { page: "terminals" };'));
  assert.ok(app.includes('case "terminals": showView("terminals"); globalThis.TerminalsPage.open(); break;'));
  assert.ok(app.includes('globalThis.TerminalsPage?.stop();'));
  assert.ok(/TerminalsPage\.create\(\{[\s\S]{0,200}terminalPost\(path, body\)/.test(app),
    "buttons post through terminalPost");
  assert.ok(app.includes("grantVerbs: (g) => terminalGrantVerbs(g),"),
    "the page's grant buttons are the #term-remote line's");
  const gate = app.slice(app.indexOf("async function refreshTerminalGate()"));
  assert.ok(gate.slice(0, 800).includes("terminalNavBadge(pending.length);"),
    "the notice gate's poll keeps the badge current off the page");
  console.log("terminalspage_check: ok");
})().catch((e) => { console.error(e); process.exit(1); });
