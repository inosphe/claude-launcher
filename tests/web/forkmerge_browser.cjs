/* The quick-fork merge dialogs, against the full shipped UI with a fixture
   daemon (claunch-fnu6g.6, G1).

   The merge press asks the daemon for the shared checkout's reading
   (GET /api/sessions/<name>/merge-check) and puts up two dialogs: the
   origin tree's uncommitted changes first (cancel / continue with an
   archive), then the commits the origin's branch lacks (forced merge / ask
   the session by message / discard / cancel). The forced merge is drawn
   but disabled when the daemon's guards refuse it, with the reason in the
   body. Nothing found is no dialog at all.

   This harness holds only what the person sees -- titles, the answer
   buttons, which one is disabled, and the value the dialog hands back. It
   loads the real app.js from the fixture server; the daemon-side judgment
   is tests/test_fork_merge_check.py's. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const fork = {
  name: "a-qf1", status: "exited", held_at: null, paused_at: null,
  quick_fork_of: "a", harness: "claude", conversation_id: "c1",
  cwd: "/repo", handoff: null,
};

// What the merge-check endpoint answers; each case overwrites it.
const fixture = { mergeCheck: null };

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") {
      data = { sessions: [fork], llm_configured: false };
    } else if (/^\/api\/sessions\/[^/]+\/merge-check$/.test(url.pathname)) {
      data = fixture.mergeCheck || {};
    } else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles|vm|batch)$/.test(url.pathname)) {
      data = [];
    }
    res.end(JSON.stringify(data));
    return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html"
    : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

const found = (over = {}) => ({
  session: "a-qf1", cwd: "/repo", forked_branch: "feature", forked_head: "0".repeat(40),
  checked: true, reason: "", findings: true, head: "a".repeat(40),
  continuous: true, branch_changed: true, branch: "copy",
  fork_commits: { count: 1, sample: [{ sha: "a".repeat(40), short: "aaaaaaa", subject: "copy work" }] },
  other_commits: { count: 0, sample: [] },
  unmerged: { base: "feature", count: 1,
    fork_commits: { count: 1, sample: [{ sha: "a".repeat(40), short: "aaaaaaa", subject: "copy work" }] },
    other_commits: { count: 0, sample: [] } },
  dirty: { count: 2, sample: ["base.txt", "new.txt"] },
  target: "a", lineage: [{ name: "a", state: "live" }],
  guards: { allowed: false, reasons: { checkout: "원본 트리가 main checkout이다" } },
  actions: ["message", "discard"],
  lines: [
    "원본 트리 브랜치 변경: feature → copy",
    "복사본(a-qf1)이 만든 커밋 1개: aaaaaaa copy work",
    "원본 트리에 커밋되지 않은 변경 2개(작성자 구분 불가): base.txt, new.txt",
  ],
  ...over,
});

const modalOpen = async (page) => page.evaluate(() =>
  !document.getElementById("modal-overlay").classList.contains("hidden"));
const modalText = async (page) => page.evaluate(() => ({
  title: document.getElementById("modal-title").textContent,
  body: document.getElementById("modal-body").textContent,
  buttons: [...document.querySelectorAll("#modal-actions button")]
    .map(b => ({ label: b.textContent, disabled: b.disabled })),
}));
const clickButton = async (page, label) => {
  await page.evaluate(l => {
    const btn = [...document.querySelectorAll("#modal-actions button")]
      .find(b => b.textContent === l);
    if (!btn) throw new Error(`no button ${l}`);
    btn.click();
  }, label);
};

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on("pageerror", e => errors.push(String(e)));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
    const origin = `http://127.0.0.1:${server.address().port}`;
    await page.goto(origin);
    await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });

    // --- both findings: two dialogs, the disabled forced merge ----------
    fixture.mergeCheck = found();
    await page.evaluate(() => { window.__g1 = confirmForkMerge("a-qf1"); });
    await page.waitForFunction(() => !document.getElementById("modal-overlay")
      .classList.contains("hidden"));
    let shown = await modalText(page);
    assert.match(shown.title, /미반영 변경/, `first dialog title: ${shown.title}`);
    assert.match(shown.title, /a-qf1 → a/, `the target is in the title: ${shown.title}`);
    assert.deepEqual(shown.buttons.map(b => b.label), ["취소", "계속(패치 보관)"]);
    assert.match(shown.body, /base\.txt/, "the uncommitted paths are listed");

    await clickButton(page, "계속(패치 보관)");
    await page.waitForFunction(() => document.getElementById("modal-title").textContent
      .includes("미머지 커밋"));
    shown = await modalText(page);
    assert.match(shown.body, /커밋 1개를 어떻게/);
    assert.match(shown.body, /강제 git merge 불가: .*main checkout/,
      "the refused forced merge says why");
    const byLabel = Object.fromEntries(shown.buttons.map(b => [b.label, b]));
    assert.deepEqual(Object.keys(byLabel), ["취소", "강제 git merge",
      "세션에 머지 요청(메시지)", "커밋 버리기"]);
    assert.equal(byLabel["강제 git merge"].disabled, true,
      "the forced merge is drawn disabled when the guards refuse it");
    assert.equal(byLabel["커밋 버리기"].disabled, false);

    await clickButton(page, "세션에 머지 요청(메시지)");
    const answer = await page.evaluate(() => window.__g1);
    assert.deepEqual(answer, { premerge: { action: "message", archive: true } },
      "the dialog hands back the action and the archive choice");
    assert.equal(await modalOpen(page), false, "the dialog closes on an answer");

    // --- the guards allow it: the forced merge is a live answer --------
    fixture.mergeCheck = found({
      guards: { allowed: true, reasons: {} }, actions: ["merge", "message", "discard"] });
    await page.evaluate(() => { window.__g1 = confirmForkMerge("a-qf1"); });
    await page.waitForFunction(() => !document.getElementById("modal-overlay")
      .classList.contains("hidden"));
    shown = await modalText(page);
    // the dirty dialog comes first; continue past it to the commits
    if (shown.title.includes("미반영 변경")) {
      await clickButton(page, "계속(패치 보관)");
      await page.waitForFunction(() => document.getElementById("modal-title").textContent
        .includes("미머지 커밋"));
      shown = await modalText(page);
    }
    assert.equal(shown.buttons.find(b => b.label === "강제 git merge").disabled, false);
    await clickButton(page, "강제 git merge");
    const mergeAnswer = await page.evaluate(() => window.__g1);
    assert.deepEqual(mergeAnswer, { premerge: { action: "merge", archive: true } });

    // --- nothing found: no dialog at all -------------------------------
    fixture.mergeCheck = found({
      findings: false, branch_changed: false,
      fork_commits: { count: 0, sample: [] },
      unmerged: { base: "feature", count: 0,
        fork_commits: { count: 0, sample: [] }, other_commits: { count: 0, sample: [] } },
      dirty: { count: 0, sample: [] }, guards: { allowed: true, reasons: {} }, lines: [],
    });
    const plain = await page.evaluate(() => confirmForkMerge("a-qf1"));
    assert.deepEqual(plain, { premerge: null }, "no findings hands back no disposition");
    assert.equal(await modalOpen(page), false, "no findings puts up no dialog");

    // --- no record: G0's skipped line is still shown -------------------
    fixture.mergeCheck = {
      session: "a-qf1", checked: false, reason: "fork 시점 기록 없음, 검사 생략",
      findings: false, lines: ["fork 시점 기록 없음, 검사 생략"],
    };
    await page.evaluate(() => { window.__g1 = confirmForkMerge("a-qf1"); });
    await page.waitForFunction(() => !document.getElementById("modal-overlay")
      .classList.contains("hidden"));
    shown = await modalText(page);
    assert.match(shown.body, /fork 시점 기록 없음/);
    await clickButton(page, "취소");
    assert.equal(await page.evaluate(() => window.__g1), null, "cancel hands back null");

    // Boot calls endpoints this fixture does not model; only the dialog's own
    // code is judged here, so an error is a failure when it names them.
    const mine = errors.filter(e => /confirmForkMerge|merge-check|mkDialog|showModal/.test(e));
    assert.deepEqual(mine, [], `no dialog errors: ${mine.join(" | ")}`);
    console.log("fork merge dialogs: two stages, disabled forced merge, "
      + "no dialog when clean, skipped record shown");
  } finally {
    await browser.close();
    server.close();
  }
})().catch(err => { console.error(err); process.exit(1); });
