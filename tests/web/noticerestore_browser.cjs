/* Entering the page puts back the cards that were standing when the reader
   left, and nothing else (claunch-q9hod). claunch-0a5nk.1.1 put up no card at
   all for what was already there, which kept the corner from filling at once
   and also emptied the stack the reader was working through on every reload.
   The daemon keeps which cards are up (POST /api/notices/sync, `standing`).

   Pinned here, in a real browser against the shipped app.js:
   1. a request on the standing list comes back as a card; one the first
      answer lists that is not on it stays quiet (history, bell); one on the
      list that is no longer pending builds nothing;
   2. a sticky notice on the list comes back; one not on it is history only;
   3. a card that goes up is sent as `up`, and × sends `down`;
   4. a list that arrives after the kind's first answer still lets its
      request back (the order of the answers does not decide);
   5. a daemon whose sync answers without the list leaves the page as
      claunch-0a5nk.1.1 had it: no card for what was there;
   6. boot() does not wait for the list: with the sync answer held, the
      page finishes booting, and a sticky notice raised while it loaded
      comes back once the list lands (one history row, not two);
   7. the list is the union of every device, so at most
      NOTICE_STANDING_RESTORE_MAX cards come back -- the newest ones;
   8. a notice held back while the list was out and settled before it came
      is not put back, and its ref is sent down (claunch-q9hod.1);
   9. refs that name nothing waiting take no place under the cap: the
      newest waiting ones fill it (claunch-q9hod.1);
  10. the same when the list lands after the first answer: a quieted
      request answered meanwhile takes no place (claunch-q9hod.1);
  11. a delete the daemon holds (claunch-nc3lk): a browser that pressed
      nothing keeps the card down even with the request on the standing
      list, the panel names it as deleted with a Restore press, and Restore
      stands the card back up in this browser.

   The fixture holds /api/daemon, which is the answer boot() waits on: while
   it is held the page is in its loading window. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

let daemonHeld = true;
const daemonWaiters = [];
let syncHeld = false;
const syncWaiters = [];
let standing = [];          // what the fixture's sync answers; null: no field
let deleted = [];           // `gate:<kind>:<id>` records the fixture answers as deleted
const sent = [];            // standing changes the page posted
function holdDaemon() { daemonHeld = true; daemonWaiters.length = 0; }
function releaseDaemon() {
  daemonHeld = false;
  while (daemonWaiters.length) daemonWaiters.pop()();
}
function releaseSync() {
  syncHeld = false;
  while (syncWaiters.length) syncWaiters.pop()();
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    let raw = "";
    req.on("data", (c) => { raw += c; });
    req.on("end", () => {
      const answer = () => {
        res.setHeader("Content-Type", "application/json");
        if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
        let data = {};
        if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
        else if (url.pathname === "/api/sessions") data = { sessions: [], llm_configured: false };
        else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
        else if (url.pathname === "/api/notices/sync") {
          try {
            const body = JSON.parse(raw || "{}");
            for (const ch of body.standing || []) sent.push(ch);
          } catch { /* not JSON: nothing recorded */ }
          data = { epoch: "e1", seq: 0, changes: [], conflicts: [] };
          if (deleted.length) {
            data.seq = 1;
            data.changes = deleted.map((id) => ({ id, read: null, read_seq: 0,
              dismissed: false, deleted: true, seq: 1, at: "" }));
          }
          if (standing !== null) data.standing = standing.map((ref) => ({ ref, at: "" }));
        }
        res.end(JSON.stringify(data));
      };
      if (url.pathname === "/api/daemon" && daemonHeld) { daemonWaiters.push(answer); return; }
      if (url.pathname === "/api/notices/sync" && syncHeld) { syncWaiters.push(answer); return; }
      return answer();
    });
    return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

const press = (label) => ({ label, path: `/api/cflow2/answer/${label}`, body: { option: label } });
const ask = (id) => ({
  id, session: "s6261", label: "settle/closure-choice/ask-pose",
  node: "settle/closure-choice/ask-pose", workflow: "improv-worker-v2",
  prompt: `문제: ${id} — 이 세션을 끝낼지 정한다.`,
  presses: ["end", "hold"].map(press),
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];
    let page;
    const load = async () => {
      holdDaemon();
      if (page) await page.context().close();
      const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      page = await ctx.newPage();
      page.on("pageerror", e => errors.push(String(e)));
      await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.waitForFunction(() => typeof applyRunGate === "function" && !!document.getElementById("notices"));
      await page.evaluate(() => { window.runGateFeed = () => {}; });
    };
    const settle = () => page.evaluate(() => new Promise(done => {
      let n = 3; const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    const release = async () => {
      releaseDaemon();
      await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
      await settle();
    };
    const known = (id) => page.evaluate((rid) => !!notices.get(RUN_GATE_PREFIX + rid), id);
    const noticeUp = (text) => page.evaluate((t) => [...document.querySelectorAll("#notices .notice")]
      .some(n => n.textContent.includes(t)), text);
    const listLoaded = () => page.waitForFunction(() => noticeStanding.loaded === true, null, { timeout: HARNESS_TIMEOUT });
    // Both feeds of the ask kind answer, so the kind is primed now.
    const firstAnswer = (recs) => page.evaluate((rs) => {
      gateFirstLoadPrimeAsk("v1", rs, true);
      applyRunGate(rs, []);
    }, recs);

    // 1 + 2. the standing list decides what comes back.
    standing = ["gate:ask:ask-a", "gate:ask:ask-b", "gate:ask:ask-gone", "key:qa-q1"];
    sent.length = 0;
    await load();
    await listLoaded();
    await firstAnswer([ask("ask-a"), ask("ask-b"), ask("ask-c"), ask("ask-d")]);
    await page.evaluate(() => {
      notify("qa standing", "was up when the reader left", { source: "qa", key: "qa-q1", sticky: true });
      notify("qa new", "arrived while nobody looked", { source: "qa", key: "qa-q2", sticky: true });
    });
    await release();
    assert.equal(await known("ask-a"), true, "a standing request comes back");
    assert.equal(await known("ask-b"), true, "and the other one");
    assert.equal(await known("ask-c"), false, "a request not on the list stays quiet");
    assert.equal(await known("ask-d"), false, "so does the other one");
    assert.equal(await known("ask-gone"), false, "a standing ref no longer pending builds nothing");
    const quiet = await page.evaluate(() => ({
      history: noticeHistory.some(e => e.gate && e.gate.rid === "ask-c" && e.status === "pending"),
      pending: (gatePending.ask || []).map(r => String(r.id)).sort(),
    }));
    assert.equal(quiet.history, true, "the quiet request is in the history");
    assert.deepEqual(quiet.pending, ["ask-a", "ask-b", "ask-c", "ask-d"],
      "every request is still waiting, quiet or not");
    assert.equal(await noticeUp("qa standing"), true, "a standing notice comes back");
    assert.equal(await noticeUp("qa new"), false, "a notice not on the list is history only");
    assert.equal(await page.evaluate(() => noticeHistory.some(e => e.title === "qa new")), true,
      "and it is in the history");

    // 3. up for what is placed, down for ×.
    await page.waitForFunction(() => noticeStanding.out.size === 0 && !noticeSync.busy, null, { timeout: HARNESS_TIMEOUT });
    await page.waitForTimeout(200);
    const ups = sent.filter(c => c.up).map(c => c.ref);
    for (const ref of ["gate:ask:ask-a", "gate:ask:ask-b", "key:qa-q1"]) {
      assert.ok(ups.includes(ref), `${ref} was sent up (${JSON.stringify(ups)})`);
    }
    assert.ok(!ups.includes("gate:ask:ask-c"), "a quiet request is not sent up");
    sent.length = 0;
    await page.evaluate(() => {
      const card = notices.get(RUN_GATE_PREFIX + "ask-a");
      card.node.querySelector(".notice-close").click();
    });
    await page.waitForFunction(() => noticeStanding.out.size === 0 && !noticeSync.busy, null, { timeout: HARNESS_TIMEOUT });
    await page.waitForTimeout(200);
    assert.deepEqual(sent.filter(c => !c.up).map(c => c.ref), ["gate:ask:ask-a"], "× sent ask-a down");

    // 4. the list arrives after the kind's first answer.
    standing = ["gate:ask:ask-late"];
    syncHeld = true;
    await load();
    await firstAnswer([ask("ask-late"), ask("ask-other")]);
    await settle();
    assert.equal(await known("ask-late"), false, "before the list, the first answer is quiet");
    releaseSync();
    await listLoaded();
    await release();
    assert.equal(await known("ask-late"), true, "the late list lets its request back");
    assert.equal(await known("ask-other"), false, "and only that one");

    // 6. boot() does not wait for a held list; a held-back notice comes back late.
    standing = ["key:qa-late"];
    syncHeld = true;
    await load();
    await page.evaluate(() => {
      notify("qa late", "raised while loading", { source: "qa", key: "qa-late", sticky: true });
    });
    await release();
    assert.equal(await page.evaluate(() => noticeStanding.loaded), false, "the list is still out");
    assert.equal(await noticeUp("qa late"), false, "no card before the list");
    releaseSync();
    await listLoaded();
    await settle();
    assert.equal(await noticeUp("qa late"), true, "the late list puts the notice back");
    assert.equal(await page.evaluate(() => noticeHistory.filter(e => e.title === "qa late").length), 1,
      "and it wrote one history row");

    // 7. the cap: twelve standing, the newest ten come back.
    const many = Array.from({ length: 12 }, (_, i) => `ask-m${String(i).padStart(2, "0")}`);
    standing = many.map(id => `gate:ask:${id}`);   // oldest first, as the daemon answers
    await load();
    await listLoaded();
    await firstAnswer(many.map(ask));
    await release();
    const max = await page.evaluate(() => NOTICE_STANDING_RESTORE_MAX);
    const back = [];
    for (const id of many) if (await known(id)) back.push(id);
    assert.equal(back.length, max, `at most ${max} come back (${JSON.stringify(back)})`);
    assert.deepEqual(back, many.slice(-max), "the newest ones");

    // 8. held back, then settled before the list came: no card, sent down.
    standing = ["key:qa-settled"];
    syncHeld = true;
    sent.length = 0;
    await load();
    await page.evaluate(() => {
      notify("qa settled", "answered while loading", { source: "qa", key: "qa-settled", sticky: true });
    });
    assert.equal(await page.evaluate(() => noticeStanding.missed.has("key:qa-settled")), true,
      "the notice is held back for the list");
    await page.evaluate(() => dismissNotice("qa-settled"));
    await release();
    releaseSync();
    await listLoaded();
    await settle();
    assert.equal(await noticeUp("qa settled"), false, "a settled notice is not put back");
    await page.waitForFunction(() => noticeStanding.out.size === 0 && !noticeSync.busy, null, { timeout: HARNESS_TIMEOUT });
    await page.waitForTimeout(200);
    assert.ok(sent.some(c => c.ref === "key:qa-settled" && !c.up),
      `the settled ref was sent down (${JSON.stringify(sent)})`);

    // 9. handled refs take no place: three settled refs are the newest on
    //    the list, and the ten newest waiting requests still come back.
    standing = many.map(id => `gate:ask:${id}`)
      .concat(["gate:ask:done-0", "gate:ask:done-1", "key:qa-done"]);
    await load();
    await listLoaded();
    await firstAnswer(many.map(ask));
    await release();
    const back9 = [];
    for (const id of many) if (await known(id)) back9.push(id);
    assert.deepEqual(back9, many.slice(-max), `the newest waiting ones fill the cap (${JSON.stringify(back9)})`);

    // 10. the list lands after the first answer; the newest standing request
    //     was answered in between and takes no place.
    standing = many.map(id => `gate:ask:${id}`);
    syncHeld = true;
    await load();
    await firstAnswer(many.map(ask));
    await page.evaluate((rs) => applyRunGate(rs, []), many.slice(0, -1).map(ask));
    releaseSync();
    await listLoaded();
    await release();
    const back10 = [];
    for (const id of many) if (await known(id)) back10.push(id);
    assert.deepEqual(back10, many.slice(-max - 1, -1),
      `the answered one takes no place (${JSON.stringify(back10)})`);

    // 5. a daemon without the list: nothing comes back.
    standing = null;
    await load();
    await listLoaded();
    await firstAnswer([ask("ask-a")]);
    await release();
    assert.equal(await known("ask-a"), false, "no list, no card for what was there");

    // 11. a delete is the daemon's, so a browser that never pressed it keeps
    //     the card away (claunch-nc3lk). This context has its own empty
    //     localStorage: the only thing that can keep the card down is the
    //     daemon's record. The standing list alone would put it back, so this
    //     is the case the per-browser delete could not answer.
    standing = ["gate:ask:ask-d1", "gate:ask:ask-d2"];
    deleted = ["gate:ask:ask-d1"];
    await load();
    assert.equal(await page.evaluate(() => localStorage.getItem("claunch.noticeDeleted")), null,
      "this browser has deleted nothing itself");
    await listLoaded();
    await firstAnswer([ask("ask-d1"), ask("ask-d2")]);
    await release();
    await page.waitForFunction(() => noticeSync.seq > 0 && !noticeSync.busy, null, { timeout: HARNESS_TIMEOUT });
    await settle();
    await page.waitForTimeout(300);
    assert.equal(await known("ask-d1"), false,
      "a request deleted on the daemon builds no card here, standing list or not");
    assert.equal(await known("ask-d2"), true, "the other standing request comes back as usual");
    assert.equal(await page.evaluate(() => gateIsDeleted("ask", "ask-d1")), true,
      "the daemon's delete is what says so");
    assert.equal(await page.evaluate(() =>
      noticeHistory.some(e => e.gate && e.gate.rid === "ask-d1")), false,
      "and no history row was written for it");
    const row = await page.evaluate(() => {
      noticePanelToggle(true);
      if (typeof noticePanelTabSet === "function") noticePanelTabSet("waiting");
      noticePanelPaint();
      const body = document.getElementById("notice-panel-body");
      return (body && body.textContent) || "";
    });
    assert.ok(row.includes("Deleted, still waiting (1)"),
      `the panel names it as deleted, not waiting (${row.replace(/\s+/g, " ").slice(0, 260)})`);
    await page.evaluate(() => {
      const press = [...document.querySelectorAll("#notice-panel-body button")]
        .find(b => b.textContent.trim() === "Restore");
      if (press) press.click();
    });
    await settle();
    assert.equal(await page.evaluate(() => gateIsDeleted("ask", "ask-d1")), false,
      "Restore brings it back in this browser");
    assert.equal(await known("ask-d1"), true, "and the card stands again");
    deleted = [];

    assert.deepEqual(errors, [], `no page errors: ${errors.join(" | ")}`);
    console.log("noticerestore_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
