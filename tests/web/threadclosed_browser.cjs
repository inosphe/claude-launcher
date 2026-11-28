/* The session pane's thread list with closed threads (claunch-8aw16.16), in a
   real browser: the real index.html, the real threads-pane.js and the real
   stylesheet; only the daemon is a fixture.

   What the person asked for: closing a thread has to shorten the list. So
   the list is split in two --
     1. a closed thread that took messages after it was closed is NOT folded:
        it stays in the list with its 「닫힘 · 새 글 N」 chip (the person's
        "이 경우에는 접히지 않고 항상 표시" case);
     2. a closed thread with nothing said since the close waits under the list
        behind 「닫힌 쓰레드 N개 펼치기」, and only its rows appear when that is
        pressed -- the open rows are not redrawn away from the list;
     3. pressing it again folds them back;
     4. an open thread never lands in the folded section.

   The server side of the same rule (an agent's post does not reopen the
   thread, and `new_posts` counts from the close) is pinned by
   tests/test_threads_store.py; this file is the screen.
*/
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "application/javascript", ".css": "text/css", ".html": "text/html" };

function row(id, title, status, extra = {}) {
  return {
    id, title, status, session: "s1", guests: [], links: [], last_seq: 4,
    user_read: 4, agent_read: 4, user_unread: 0, agent_unread: 0, closed_seq: 0, new_posts: 0,
    created_at: "2026-11-27T10:00:00+00:00", updated_at: "2026-11-27T10:05:00+00:00",
    ...extra,
  };
}

const OPEN = row("th-000001", "열린 쓰레드", "open");
const QUIET = row("th-000002", "조용한 닫힌 쓰레드", "closed", { closed_seq: 4 });
const TALKED = row("th-000003", "닫힌 뒤 글이 온 쓰레드", "closed", { closed_seq: 2, new_posts: 2, last_seq: 4 });
const THREADS = [OPEN, TALKED, QUIET];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/threads") {
      return res.end(JSON.stringify({ open: 1, total: 3, threads: THREADS, guest_threads: [] }));
    }
    const tid = url.pathname.match(/^\/api\/threads\/(th-\d+)$/);
    if (tid) {
      const t = THREADS.find((x) => x.id === tid[1]);
      return res.end(JSON.stringify({ thread: t, messages: [] }));
    }
    return res.end("{}");
  }
  const rel = url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, "");
  const file = path.join(root, rel);
  try {
    const data = fs.readFileSync(file);
    res.setHeader("Content-Type", TYPES[path.extname(file)] || "application/octet-stream");
    res.end(data);
  } catch { res.statusCode = 404; res.end(); }
});

/* Mount the real pane and read the list back: which rows are in it, whether
   the folded section is open, and what the closed rows say. */
async function mount(page) {
  await page.evaluate(() => {
    document.getElementById("probe-host")?.remove();
    const host = document.createElement("div");
    host.id = "probe-host";
    host.style.cssText = "position:fixed;top:0;left:0;width:1000px;height:700px;background:#0d1117;z-index:99999;";
    document.body.append(host);
    globalThis.__host = host;
    globalThis.TalkPane.mount(host, "s1", { mode: "threads", api: (p, o) => fetch(p, o) });
  });
  await page.waitForFunction(() => {
    const host = globalThis.__host;
    return host && (host.querySelector(".th-list") || host.querySelector(".th-closed-toggle"));
  }, null, { timeout: HARNESS_TIMEOUT });
}

async function state(page) {
  return page.evaluate(() => {
    const host = globalThis.__host;
    const list = host.querySelector(".th-list:not(.th-list-guest)");
    const ids = (ul) => (ul ? [...ul.querySelectorAll("li.th-item")].map((li) => li.dataset.id) : []);
    const toggle = host.querySelector(".th-closed-toggle");
    const sec = host.querySelector(".th-closed-sec");
    const rowOf = (id) => [...host.querySelectorAll("li.th-item")].find((li) => li.dataset.id === id);
    const chip = (id) => {
      const li = rowOf(id);
      const c = li && [...li.querySelectorAll(".th-chip")].map((x) => x.textContent.trim());
      return c || [];
    };
    return {
      list: ids(list),
      folded: ids(sec && sec.querySelector(".th-list")),
      toggle: toggle ? toggle.textContent.trim() : null,
      expanded: toggle ? toggle.getAttribute("aria-expanded") : null,
      chips: { open: chip("th-000001"), quiet: chip("th-000002"), talked: chip("th-000003") },
    };
  });
}

(async () => {
  const port = await safeListen(server);
  const browser = budgeted(await chromium.launch());
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${port}/`);
    await page.waitForFunction(() => !!globalThis.TalkPane, null, { timeout: HARNESS_TIMEOUT });
    await mount(page);

    let s = await state(page);
    assert.deepEqual(s.list.sort(), ["th-000001", "th-000003"],
      "the list holds the open thread and the closed one with new posts");
    assert.deepEqual(s.folded, [], "the folded section draws no rows while it is shut");
    assert.equal(s.toggle, "닫힌 쓰레드 1개 펼치기 ▾", "one quiet closed thread waits under the list");
    assert.equal(s.expanded, "false", "the folded section starts shut");
    assert.ok(s.chips.talked.some((c) => c === "닫힘 · 새 글 2"),
      `the closed thread with new posts says so: ${JSON.stringify(s.chips.talked)}`);
    assert.ok(!s.chips.open.some((c) => c.startsWith("닫힘")), "an open thread carries no closed chip");
    assert.ok(!s.chips.quiet.length, "the quiet closed thread is not drawn above the fold");

    await page.click(".th-closed-toggle");
    await page.waitForFunction(() => !!globalThis.__host.querySelector(".th-closed-sec li.th-item"), null,
      { timeout: HARNESS_TIMEOUT });
    s = await state(page);
    assert.deepEqual(s.folded, ["th-000002"], "pressing the toggle draws the quiet closed thread");
    assert.deepEqual(s.list.sort(), ["th-000001", "th-000003"], "the open rows stay in the list");
    assert.equal(s.toggle, "닫힌 쓰레드 1개 접기", "the toggle now offers to fold them back");
    assert.equal(s.expanded, "true", "the section says it is open");

    await page.click(".th-closed-toggle");
    await page.waitForFunction(() => !globalThis.__host.querySelector(".th-closed-sec li.th-item"), null,
      { timeout: HARNESS_TIMEOUT });
    s = await state(page);
    assert.deepEqual(s.folded, [], "pressing it again folds them away");

    assert.deepEqual(errors, [], "the page raised no errors");
    console.log("closed-thread list checks passed");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
