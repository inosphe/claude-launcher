/* The ask kind has two feeds, and its first answer is both of their first
   answers (claunch-0a5nk.1.1.1).

   `personGateRecords` builds the ask set from the v1 cflow cache and the v2
   rail cache and hands one merged list to the channel, so the kind's
   first-answer rule used to be decided by whichever poll answered first. A
   board with no v1 runs answers the v1 poll with an empty list: the kind was
   primed with nothing, and the rail's answer then read every run that was
   already waiting as a new arrival. The reader saw five cards on entering
   the page.

   Pinned here, in a real browser against the shipped app.js, in BOTH
   arrival orders:
   1. entering the page puts up no card, whoever answers first;
   2. every waiting run is in the history and counted by the bell;
   3. the quiet rows carry Show card, and it puts the card up;
   4. a request that arrives after both answers has its card.

   The order is forced by holding the first request of one feed until the
   other has answered. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

// The shape the reader's screenshot shows: five sessions waiting on a person
// when the page opens. Every run on today's board is a v2 run.
const WAITING = ["s6934", "s6929", "s6912", "s6931", "worker-3x2wa"];

// `closure-choice` is the fixture's step: a round-end plan gate that still
// raises a card. The two closing questions (end-decision, release-decision)
// went quiet on 2026-11-12 and no longer draw one.
function railRow(session) {
  return {
    session, scope: session, cwd: "/w", workflow: "improv-worker-v2",
    gated: true, status: "waiting_approval",
    answers: [{
      kind: "ask", ask: `ask-${session}`,
      instance: "settle/closure-choice/ask-pose",
      label: "settle/closure-choice/ask-pose",
      prompt: `문제: ${session} 회차 정리까지 끝났다. 이 세션을 끝낼지 정한다.`,
      prompt_md: `문제: ${session} 회차 정리까지 끝났다. 이 세션을 끝낼지 정한다.`,
      criteria: [], presses: [{ label: "end" }, { label: "hold" }],
      opened_at: Math.floor(Date.now() / 1000) - 600,
    }],
  };
}

/* Which feed answers its first request first, and the gate that makes the
   other wait for it. `waiting` holds the held feed's answer until the
   leading one has gone out. */
let leader = "v1";
let answered = false;
const holdbacks = [];

function reset(first) {
  leader = first;
  answered = false;
  holdbacks.length = 0;
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    const answer = () => {
      res.setHeader("Content-Type", "application/json");
      if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
      let data = {};
      if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
      else if (url.pathname === "/api/sessions") {
        data = {
          sessions: WAITING.map((n) => ({ name: n, status: "running" })),
          llm_configured: false,
        };
      } else if (url.pathname === "/api/cflow") data = { runs: [] };   // no v1 runs
      else if (url.pathname === "/api/cflow2/rail") {
        const rows = {};
        for (const s of WAITING) rows[s] = railRow(s);
        data = { rows, now: Date.now() / 1000 };
      } else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) {
        data = [];
      }
      res.end(JSON.stringify(data));
    };
    const feed = url.pathname === "/api/cflow" ? "v1"
      : url.pathname === "/api/cflow2/rail" ? "v2" : null;
    // The first request of the feed that is not leading waits for the other
    // one's first answer. Later polls go straight through: by then the page
    // is running and this file is only about the first answer.
    if (feed && feed !== leader && !answered) { holdbacks.push(answer); return; }
    if (feed && feed === leader) {
      res.on("finish", () => {
        answered = true;
        while (holdbacks.length) holdbacks.pop()();
      });
    }
    return answer();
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
    const load = async (first) => {
      reset(first);
      if (page) await page.context().close();
      const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } });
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
    const state = () => page.evaluate(() => ({
      cards: [...document.querySelectorAll("#notices .run-gate")]
        .map((n) => n.textContent.trim().slice(0, 30)),
      quiet: [...(typeof gateFirstLoadQuiet !== "undefined" ? gateFirstLoadQuiet : [])].sort(),
      pending: ((typeof gatePending === "object" && gatePending && gatePending.ask) || [])
        .map((r) => String(r.id)).sort(),
      history: noticeHistory
        .filter((e) => e.gate && e.gate.type === "ask" && e.status === "pending")
        .map((e) => String(e.gate.rid)).sort(),
      bell: (document.querySelector(".notice-bell-count") || {}).textContent || "",
    }));

    const want = WAITING.map((s) => `ask-${s}`).sort();
    for (const first of ["v1", "v2"]) {
      await load(first);
      let s = await state();
      assert.deepEqual(s.cards, [],
        `${first} first: entering the page put up ${s.cards.length} card(s): ` +
        JSON.stringify(s.cards));
      assert.deepEqual(s.pending, want, `${first} first: every waiting run is pending`);
      assert.deepEqual(s.history, want,
        `${first} first: every waiting run has its history row`);
      assert.deepEqual(s.quiet, want.map((id) => `ask:${id}`),
        `${first} first: every waiting run was listed by a first answer`);
      assert.equal(s.bell, String(want.length),
        `${first} first: the bell counts all of them, got ${s.bell}`);

      // 3. Show card puts one up, by hand. The row is titled with the
      // session, not with the request id.
      await page.evaluate(() => noticePanelToggle());
      await settle();
      const shown = await page.evaluate(() => {
        const row = [...document.querySelectorAll("#notice-panel .notice-row.pending")]
          .find((r) => r.textContent.includes("s6934"));
        const btn = row && [...row.querySelectorAll("button")]
          .find((b) => b.textContent.trim() === "Show card");
        if (btn) btn.click();
        return !!btn;
      });
      await settle();
      assert.equal(shown, true, `${first} first: the quiet row carries Show card`);
      const withCard = await page.evaluate(() =>
        !!notices.get(RUN_GATE_PREFIX + "ask-s6934"));
      assert.equal(withCard, true, `${first} first: Show card put its card up`);
      await page.evaluate(() => noticePanelToggle());
      await settle();

      // 4. A request that arrives after both answers has its card.
      await page.evaluate((session) => {
        cflow2RailCache = Object.assign({}, cflow2RailCache);
        cflow2RailCache[session] = {
          session, scope: session, cwd: "/w", workflow: "improv-worker-v2",
          gated: true, status: "waiting_approval",
          answers: [{
            kind: "ask", ask: `ask-${session}`,
            instance: "settle/closure-choice/ask-pose",
            label: "settle/closure-choice/ask-pose",
            prompt: `문제: ${session} 이 세션을 끝낼지 정한다.`,
            presses: [{ label: "end" }, { label: "hold" }],
            opened_at: Math.floor(Date.now() / 1000),
          }],
        };
        sessionsCache = sessionsCache.concat([{ name: session, status: "running" }]);
      }, "s7001");
      await page.evaluate(() => runGateFeed("v2"));
      await settle();
      const late = await page.evaluate(() => ({
        card: !!notices.get(RUN_GATE_PREFIX + "ask-s7001"),
        quiet: gateFirstLoadQuiet.has("ask:ask-s7001"),
      }));
      assert.deepEqual(late, { card: true, quiet: false },
        `${first} first: a request arriving after the first answer has its card`);
    }

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("askprime_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
