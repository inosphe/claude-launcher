/* A daemon that is still restoring its fleet answers with a part of it, and
   that answer says nothing about the gates (claunch-3jw1i).

   The port is bound before the restart has loaded every session record
   (claunch-9akgh), so for some seconds `/api/cflow2/rail` lists only the
   sessions loaded so far. The gate channel reads a request that is not
   listed as gone: it settled the history row and dropped the request's Hide,
   read, Remind and first-load-quiet marks. The next whole answer listed the
   request again with no marks, and its card went up -- a card the reader had
   put away days before came back after every daemon restart.

   The daemon now marks such an answer `partial: true`, and the page takes
   nothing from it. Pinned here, in a real browser against the shipped app.js:
   1. a partial answer in a running page leaves the pending set, the history
      rows and the Hide / read / Remind / quiet marks as they were;
   2. the whole answer after it puts up no card;
   3. a page opened DURING the restore takes its first answer from the first
      whole list: nothing goes up, everything already waiting is quiet;
   4. a request that really left the list is still settled by a whole answer. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const WAITING = ["s7204", "s6929", "s6912", "s6931", "worker-3x2wa"];

function railRow(session) {
  return {
    session, scope: session, cwd: "/w", workflow: "improv-worker-v2",
    gated: true, status: "waiting_approval", session_category: "killed",
    answers: [{
      kind: "ask", ask: `ask-${session}`,
      instance: "round/feasibility-gate", label: "feasibility-gate",
      prompt: `${session}: 이 작업을 그대로 시작하는 것을 승인하는가?`,
      prompt_md: `${session}: 이 작업을 그대로 시작하는 것을 승인하는가?`,
      criteria: [], presses: [{ label: "approve" }, { label: "decline" }],
      opened_at: Math.floor(Date.now() / 1000) - 91 * 3600,
    }],
  };
}

/* What the daemon is doing: "ready" lists `listed`; "restoring" lists only
   the sessions loaded so far and says so. */
let phase = "ready";
let listed = WAITING.slice();
const LOADED_SO_FAR = ["s6929"];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    const names = phase === "restoring" ? LOADED_SO_FAR : listed;
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") {
      data = { sessions: names.map((n) => ({ name: n, status: "exited" })),
               llm_configured: false };
    } else if (url.pathname === "/api/cflow") {
      data = { runs: [] };
      if (phase === "restoring") data.partial = true;
    } else if (url.pathname === "/api/cflow2/rail") {
      const rows = {};
      for (const s of names) rows[s] = railRow(s);
      data = { rows, now: Date.now() / 1000 };
      if (phase === "restoring") data.partial = true;
    } else if (/^\/api\/(profiles|workspaces|mesh|harnesses|roles)$/.test(url.pathname)) {
      data = [];
    }
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html"
    : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    let page;
    const load = async () => {
      if (page) await page.context().close();
      const ctx = await browser.newContext({ viewport: { width: 1200, height: 900 } });
      page = await ctx.newPage();
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      await settle();
      await settle();
    };
    const settle = () => page.evaluate(() => new Promise((done) => {
      let n = 4; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    // Both polls, as one tick of the page makes them.
    const poll = async () => {
      await page.evaluate(() => Promise.all([refreshCflow2Rail(), refreshCflow()]));
      await settle();
    };
    const state = () => page.evaluate(() => ({
      cards: [...document.querySelectorAll("#notices .run-gate")]
        .map((n) => n.textContent.trim().slice(0, 12)),
      quiet: [...gateFirstLoadQuiet].sort(),
      hidden: [...gateHiddenIds].sort(),
      read: [...gateReadIds].sort(),
      remind: [...gateRemindIds.keys()].sort(),
      pending: (gatePending.ask || []).map((r) => String(r.id)).sort(),
      history: noticeHistory
        .filter((e) => e.gate && e.gate.type === "ask" && e.status === "pending")
        .map((e) => String(e.gate.rid)).sort(),
      stored: {
        hidden: JSON.parse(localStorage.getItem(NOTICE_HIDDEN_KEY) || "[]").sort(),
        read: JSON.parse(localStorage.getItem(NOTICE_READ_KEY) || "[]").sort(),
        remind: Object.keys(JSON.parse(localStorage.getItem(NOTICE_REMIND_KEY) || "{}")).sort(),
      },
    }));
    const want = WAITING.map((s) => `ask-${s}`).sort();

    // ---- 1. a running page, a restart, and the marks the reader had set ----
    phase = "ready"; listed = WAITING.slice();
    await load();
    await poll();
    let s = await state();
    assert.deepEqual(s.pending, want, "every waiting run is pending before the restart");
    assert.deepEqual(s.cards, [], "entering the page put up no card");
    // The reader's own marks: one hidden, one read, one put aside for a day.
    // s7204 keeps only the quiet mark this load gave it -- the reader's case.
    await page.evaluate(() => {
      gateHide("ask", "ask-s6912");
      gateMarkRead("ask", "ask-s6931", true);
      gateRemind("ask", "ask-worker-3x2wa", 24 * 3600 * 1000);
    });
    await settle();
    const before = await state();
    assert.deepEqual(before.hidden, ["ask:ask-s6912"]);
    assert.deepEqual(before.read, ["ask:ask-s6931"]);
    assert.deepEqual(before.remind, ["ask:ask-worker-3x2wa"]);
    assert.ok(before.quiet.includes("ask:ask-s7204"), "s7204 was quiet from the load");

    phase = "restoring";
    await poll();
    await poll();
    s = await state();
    assert.deepEqual(s.pending, want,
      "a partial answer left the pending set alone, got " + JSON.stringify(s.pending));
    assert.deepEqual(s.history, want,
      "a partial answer settled no history row, got " + JSON.stringify(s.history));
    for (const key of ["hidden", "read", "remind", "quiet", "stored"]) {
      assert.deepEqual(s[key], before[key], `a partial answer left ${key} alone`);
    }
    assert.deepEqual(s.cards, [], "no card went up during the restore");

    // ---- 2. the whole answer returns: nothing comes back ----
    phase = "ready";
    await poll();
    await poll();
    s = await state();
    assert.deepEqual(s.cards, [],
      "the restart put a card back up: " + JSON.stringify(s.cards));
    for (const key of ["hidden", "read", "remind", "quiet", "stored"]) {
      assert.deepEqual(s[key], before[key], `after the restart ${key} is what it was`);
    }
    assert.deepEqual(s.history, want, "every row is still pending after the restart");

    // ---- 4. a whole answer still settles what really left ----
    listed = WAITING.filter((n) => n !== "s6912");
    await poll();
    s = await state();
    assert.deepEqual(s.pending, want.filter((id) => id !== "ask-s6912"),
      "a whole answer without s6912 takes it off the pending set");
    assert.deepEqual(s.hidden, [], "and its Hide mark goes with the request");
    assert.deepEqual(s.cards, [], "settling one request put up no card");

    // ---- 3. a page opened while the daemon is still restoring ----
    phase = "restoring"; listed = WAITING.slice();
    await load();
    await poll();
    s = await state();
    assert.deepEqual(s.pending, [],
      "a page opened during the restore took no gates from a partial answer");
    assert.deepEqual(s.cards, [], "and put up no card");
    phase = "ready";
    await poll();
    await poll();
    // The ask kind is primed when both feeds have answered or its wait ran
    // out (ASK_PRIME_FEED_WAIT_MS); give the first whole answers that long.
    await page.waitForFunction(() => askPrimeSettled === true, null, { timeout: HARNESS_TIMEOUT });
    await poll();
    s = await state();
    assert.deepEqual(s.pending, want, "the first whole answer lists every waiting run");
    assert.deepEqual(s.quiet, want.map((id) => `ask:${id}`),
      "and they are the kind's first answer: all quiet");
    assert.deepEqual(s.cards, [],
      "a page opened during the restore put up cards afterwards: " + JSON.stringify(s.cards));

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("gatepartial_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
