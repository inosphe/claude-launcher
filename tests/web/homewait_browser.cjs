/* The home page's "Waiting on you" card (claunch-gmjd2).

   Two kinds of debt the dashboard already knew about, in two different
   corners, are one card at the top of the home page: the run gates a person
   alone can release (`personGateRecords`, the same records the corner cards
   and the bell are fed from) and the thread answers this browser has not
   shown (`threadsRailCache` against the seen mark it stores in
   localStorage — `talkRowState`'s rule).

   This harness serves one cflow v2 rail row standing on a person ask and
   two thread rails — one with an unseen reply, one with an already-seen
   one — and pins:

   - the card counts one gate and one unread reply, and draws a row for each;
   - the gate's row names its session and its kind; the thread's names its
     session and the thread's title;
   - the already-seen thread's session is not a row (the seen mark is the
     browser's, not "anything in the rail");
   - both are buttons, so a press is a navigation, not a form submit;
   - with neither, the card says so in one line and draws no rows.

   The page is not booted (boot() is stripped from the app.js this server
   serves): this harness draws only the home grid, so every cache it reads
   is set from the server's answers before renderHome() -- boot() would
   fetch all of them on its own clock and overwrite these. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

// The daemon's clock, in epoch seconds, for the gate's opened_at.
const NOW = Math.floor(Date.now() / 1000);
const ASK = {
  kind: "ask", instance: "a/b@7", ask: "ask2-fixture", urgent: false,
  label: "settle/ask-pose", opened_at: NOW - 90,
  prompt: "이 회차를 지금 끝낼지 계속 기다릴지 정한다.",
};
const GATED = {
  cwd: "/tmp/fixture", scope: "s900@main", run: "r1", workflow: "improv-worker-v2",
  status: "waiting_approval", session_run: 3, round: 1, round_now: 1,
  current: ["ask-pose"], gated: true, blocking: true,
  answers: [ASK], urgent_asks: [], owed: ["ask: settle/ask-pose"], optional: [],
};
const THREADS = {
  sessions: {
    // Unseen: agent_seq is past the mark this harness writes.
    s901: {
      open: 1, agent_seq: 4100,
      replies: [{ seq: 4099, thread: "th-aaaaaa", title: "랜딩 확인", excerpt: "착지 요청을 보냈습니다.", at: "2026-12-11T08:00:00+00:00" },
                { seq: 4100, thread: "th-aaaaaa", title: "랜딩 확인", excerpt: "리더가 받았습니다.", at: "2026-12-11T08:05:00+00:00" }],
    },
    // Seen: agent_seq equals the mark this harness writes.
    s902: {
      open: 1, agent_seq: 500,
      replies: [{ seq: 500, thread: "th-bbbbbb", title: "이미 읽음", excerpt: "예전 답장.", at: "2026-12-10T08:00:00+00:00" }],
    },
  },
  stamp: "s1",
};
const SEEN = { s901: 4098, s902: 500 };

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions: [], llm_configured: false };
    else if (url.pathname === "/api/mesh") data = { meshes: [], outgoing: [] };
    else if (url.pathname === "/api/cflow2/rail") data = { rows: { s900: GATED }, now: NOW };
    else if (url.pathname === "/api/threads/rail") data = THREADS;
    else if (/^\/api\/(profiles|workspaces|cflow|harnesses|roles|qa|wrapup|plan|shells|sims)$/.test(url.pathname)) data = [];
    else if (/^\/api\/(qa|wrapup|plan|shells|sims)\//.test(url.pathname)) data = { sessions: {} };
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    let body = fs.readFileSync(file);
    if (url.pathname.endsWith("/app.js")) body = body.toString().replace(/^boot\(\);$/m, '');
    res.end(body);
  } catch { res.statusCode = 404; res.end(); }
});

async function measure(browser, viewport) {
  const tag = `${viewport.width}x${viewport.height}`;
  const page = await browser.newPage({ viewport, reducedMotion: "reduce", hasTouch: true });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.addInitScript(([seen]) => {
    localStorage.setItem("claunch_token:/", "fixture-token");
    localStorage.setItem("claunch_threadsseen:/", JSON.stringify(seen));
  }, [SEEN]);
  await page.goto(`http://127.0.0.1:${server.address().port}/#/`);
  // No boot(): the app draws its first home page on its own. Wait for the
  // grid, then set both caches from the fixture and draw again.
  await page.waitForFunction(() => !!document.querySelector("#home-view .home-grid"),
    null, { timeout: HARNESS_TIMEOUT });
  await page.evaluate(([gated, rows]) => {
    cflow2RailCache = { s900: gated };
    threadsRailCache = rows;
    renderHome();
  }, [GATED, THREADS.sessions]);

  const card = () => page.evaluate(() => {
    const c = document.querySelector("#home-view .home-wait");
    if (!c) return null;
    const head = c.querySelector("a.home-card-head");
    const rows = [...c.querySelectorAll(".home-wait-row")];
    return {
      subs: [...c.querySelectorAll(".home-sub")].map((p) => p.textContent),
      notes: [...c.querySelectorAll(".wf-note")].map((p) => p.textContent),
      rows: rows.map((r) => ({
        kind: r.dataset.kind,
        label: (r.querySelector(".home-wait-kind") || {}).textContent,
        session: (r.querySelector(".home-wait-session") || {}).textContent,
        text: (r.querySelector(".home-wait-text") || {}).textContent,
        tag: r.tagName,
        type: r.getAttribute("type"),
      })),
      head: head ? head.getAttribute("href") : null,
    };
  });
  const at = (c) => `${tag}: ${JSON.stringify(c)}`;

  let c = await card();
  assert.ok(c, `${tag}: the home page has a "Waiting on you" card`);
  assert.equal(c.subs[0], "1 run gate · 1 unread thread reply",
    `the card counts a gate and an unread reply at ${at(c)}`);
  assert.equal(c.rows.length, 2, `one row each at ${at(c)}`);

  const gate = c.rows.find((r) => r.kind === "gate");
  assert.ok(gate, `the gate has a row at ${at(c)}`);
  assert.equal(gate.session, "s900", `the gate's row names its session at ${at(c)}`);
  assert.equal(gate.label, "ask", `the gate's row names its kind at ${at(c)}`);
  assert.match(gate.text, /지금 끝낼지/, `the gate's row carries its question at ${at(c)}`);
  assert.equal(gate.tag, "BUTTON", "the gate's row is a button");
  assert.equal(gate.type, "button", "the gate's row is a plain button, not a submit");

  const thread = c.rows.find((r) => r.kind === "thread");
  assert.ok(thread, `the unread thread has a row at ${at(c)}`);
  assert.equal(thread.session, "s901", `the thread's row names its session at ${at(c)}`);
  assert.match(thread.text, /랜딩 확인/, `the thread's row names the thread at ${at(c)}`);
  assert.match(thread.text, /\(\+1\)/, `the thread's row counts the rest at ${at(c)}`);
  assert.equal(thread.tag, "BUTTON", "the thread's row is a button");

  assert.ok(!c.rows.some((r) => r.session === "s902"),
    `a thread this browser has already shown is not a row at ${at(c)}`);
  assert.equal(c.head, "#/threads", "the head leads to the Threads page");

  // Nothing waiting: one line, no rows.
  await page.evaluate(() => {
    cflow2RailCache = {};
    threadsRailCache = {};
    renderHome();
  });
  c = await card();
  assert.equal(c.subs[0], "nothing waits on you", `the empty card says so at ${at(c)}`);
  assert.equal(c.rows.length, 0, `the empty card draws no rows at ${at(c)}`);
  assert.ok(c.notes.some((s) => /no run is standing on a person/.test(s || "")),
    `the empty card explains at ${at(c)}`);

  assert.deepEqual(errors, [], `${tag}: no page errors: ${errors.join(" | ")}`);
  await page.close();
}

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    await measure(browser, { width: 890, height: 626 });
    await measure(browser, { width: 821, height: 600 });
    console.log("homewait_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
