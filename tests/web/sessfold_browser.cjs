/* A long section of the session panel folds in the shipped UI, and stays
   folded (or unfolded) across the panel's own poll (claunch-r9s3j).

   s29's Detail panel carried the scratch directory's every entry, a round's
   every commit and a leader's whole children roster at once. The DOM checks
   in sessfold_check.js say the wrapper is built; this one says the browser
   agrees -- the rows behind a closed fold take no room, the toggle reveals
   them, and the 2s poll does not shut a fold the reader just opened, which
   is the whole reason its state lives outside the panel.

   Requires Playwright (NODE_PATH may point to an external install).
   Run: node tests/web/sessfold_browser.cjs */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const NAME = "s9";
const session = {
  name: NAME, status: "idle", cwd: "/repo", harness: "claude", profile: "default",
  cols: 80, rows: 24, created_at: "2026-11-09T20:00:00+09:00",
  last_output_at: "2026-11-09T21:00:00+09:00", keep_alive: true,
};
const commits = Array.from({ length: 20 }, (_, i) => ({
  sha: String(i).padStart(40, "0"), short: String(i).padStart(7, "0"),
  subject: `commit ${i}`, committed_at: "2026-11-09T20:30:00+09:00",
}));
const children = Array.from({ length: 15 }, (_, i) => ({
  name: `w${i}`, status: i === 0 ? "idle" : "busy",
}));
const storage = {
  bytes: 4096 * 20, files: 20, dirs: 2, scanned_at: "2026-11-09T21:00:00+09:00",
  stale: false, truncated: false,
  entries: Array.from({ length: 20 }, (_, i) => ({
    path: `dir/file-${i}.log`, bytes: 4096, files: 1,
  })),
};

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    // No batch route: the page then reads one path per connection, which is
    // the fallback every older daemon gets and the one this fixture can
    // answer without knowing which reads the panel makes.
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") {
      data = { sessions: [session], llm_configured: false };
    } else if (url.pathname === `/api/sessions/${NAME}/meta`) {
      data = {
        session, role: { name: "leader", stance: "" },
        commits: { commits, count: commits.length },
        beads: { issues: [], reports: [] },
        meshes: [],
      };
    } else if (url.pathname === `/api/sessions/${NAME}/children`) {
      data = { children, can_spawn: true, slots: 4 };
    } else if (url.pathname === `/api/sessions/${NAME}/storage`) {
      data = storage;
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

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  let checks = 0;
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(`${e} @ ${page.url()}\n${e.stack}`));
    await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
    const origin = `http://127.0.0.1:${server.address().port}`;
    const until = (fn, arg, timeout = 5000) =>
      page.waitForFunction(fn, arg, { timeout });

    await page.goto(`${origin}/#/s/${NAME}?detail=${NAME}`);
    await page.locator("#sess-view .sess-fold-toggle").first().waitFor();
    checks++;

    /* Three sections are past their limit in this fixture: commits (20), the
       leader's children (15) and the scratch directory's entries (20).
       Storage draws from its own fetch and the roster from its own 5s poll,
       so they are waited for; the roster is the slow one, because its poll
       skips a node that is not on the page yet. */
    await until(() => document.querySelectorAll(
      "#sess-view .sess-fold").length === 3, null, HARNESS_TIMEOUT);
    const folded = () => page.evaluate(() => [...document.querySelectorAll(
      "#sess-view .sess-fold")].filter((f) => f.classList.contains("folded")).length);
    assert.equal(await folded(), 3);
    checks++;

    /* Closed means gone from the layout, not merely dimmed: that is what
       gives the sections under it their room back. */
    const shown = (sel) => page.evaluate((sel) => {
      const box = document.querySelector(sel);
      if (!box) return "missing";
      return getComputedStyle(box).display === "none" ? "hidden"
        : (box.getBoundingClientRect().height > 0 ? "shown" : "empty");
    }, sel);
    assert.equal(await shown("#sess-view .sess-commits .sess-fold-body"), "hidden");
    assert.equal(await shown("#sess-view .sess-kids .sess-fold-body"), "hidden");
    checks++;

    /* The heading and the count are what stays: the reader can still tell
       what the section is and how much of it there is. */
    assert.equal(
      await page.locator("#sess-view .sess-commits .sess-fold-toggle").innerText(),
      "Show all 20 commits");
    checks++;

    const before = await page.evaluate(
      () => document.querySelector("#sess-view .sess-commits")
        .getBoundingClientRect().height);

    await page.locator("#sess-view .sess-commits .sess-fold-toggle").click();
    await until(() => {
      const f = document.querySelector("#sess-view .sess-commits .sess-fold");
      return f && !f.classList.contains("folded");
    });
    assert.equal(await shown("#sess-view .sess-commits .sess-fold-body"), "shown");
    assert.equal(
      await page.locator("#sess-view .sess-commits .sess-fold-toggle").innerText(),
      "Hide 20 commits");
    checks++;

    const after = await page.evaluate(
      () => document.querySelector("#sess-view .sess-commits")
        .getBoundingClientRect().height);
    assert(after > before + 100, `unfolding did not make the section taller `
      + `(${before} -> ${after})`);
    checks++;

    /* The 2s poll rebuilds this whole panel. A fold held on the node would
       shut here, which is the reported symptom this design avoids. */
    await page.waitForTimeout(3000);
    assert.equal(await page.evaluate(() => {
      const f = document.querySelector("#sess-view .sess-commits .sess-fold");
      return f && !f.classList.contains("folded");
    }), true);
    checks++;

    /* And folding it back leaves the other sections' folds untouched. */
    await page.locator("#sess-view .sess-commits .sess-fold-toggle").click();
    await until(() => document.querySelector("#sess-view .sess-commits .sess-fold")
      .classList.contains("folded"));
    assert.equal(await folded(), 3);
    checks++;

    assert.deepEqual(errors, []);
    console.log(`sessfold browser checks passed (${checks})`);
  } finally {
    await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
})().catch((e) => { console.error(e); process.exitCode = 1; server.close(); });
