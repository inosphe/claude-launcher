/* Moving a session under another parent from the web UI (claunch-v5cav.1).

   Two ways in: the rail card's ↳ (beside the spawn +) and the session
   header's `↳ move`, which a narrow header puts in its ⋯ menu. Both open the
   same dialog: a combo box that filters session names as you type, walks
   them with the arrow keys, picks with Enter and moves with a second Enter
   or the Move button. The move is POST /api/sessions/<name>/parent with
   {parent}; a refusal is shown as the daemon worded it, and a success
   refreshes the rail so the card stands under its new parent.

   This drives the shipped page against a fixture daemon that keeps the
   session tree and applies the POST, so "the rail updated" is read from the
   cards' own order and depth rather than from the request alone. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const now = new Date().toISOString();

const base = (name, extra = {}) => ({
  name, status: "idle", cwd: "/repo", harness: "claude", model: "opus",
  last_output_at: now, ...extra,
});
// lead > w1 > w2; other and deny are roots; gone has exited, old is archived.
// sixty filler roots push the candidate list past the dialog's 50-row cap.
const sessions = [
  base("lead"),
  base("w1", { parent: "lead" }),
  base("w2", { parent: "w1" }),
  base("other"),
  base("deny"),
  base("gone", { status: "exited" }),
  base("old", { status: "exited", archived_at: now }),
  ...Array.from({ length: 60 }, (_, i) => base(`f${String(i).padStart(2, "0")}`)),
];
const posts = [];
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    const move = url.pathname.match(/^\/api\/sessions\/([^/]+)\/parent$/);
    if (move && req.method === "POST") {
      let raw = "";
      req.on("data", (c) => { raw += c; });
      req.on("end", () => {
        const body = JSON.parse(raw || "{}");
        const child = decodeURIComponent(move[1]);
        posts.push({ child, body });
        if (body.parent === "deny") {
          res.statusCode = 400;
          return res.end(JSON.stringify({ error: "moving w2 under deny would exceed max_depth 1" }));
        }
        const s = sessions.find((x) => x.name === child);
        const previous = s.parent || null;
        s.parent = body.parent;
        res.end(JSON.stringify({ name: child, parent: body.parent, previous, connected: [] }));
      });
      return;
    }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: true };
    else if (url.pathname.endsWith("/capture")) data = { lines: [] };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    res.end(JSON.stringify(data));
    return;
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

/* The rail as (name, depth) in drawn order, for the rows named. */
const railTree = (page, names) => page.evaluate((names) =>
  [...document.querySelectorAll("#session-list li.sess-card")]
    .filter((li) => names.includes(li.dataset.name))
    .map((li) => `${li.dataset.name}:${li.dataset.railDepth || "0"}`), names);

/* What the open dialog shows. */
const dialog = (page) => page.evaluate(() => {
  const input = document.querySelector("#modal-body .reparent-input");
  const opts = [...document.querySelectorAll("#modal-body .reparent-option")];
  const move = [...document.querySelectorAll("#modal-actions button")].find((b) => b.textContent === "Move");
  return {
    open: !document.getElementById("modal-overlay").classList.contains("hidden"),
    title: document.getElementById("modal-title").textContent,
    focused: document.activeElement === input,
    role: input && input.getAttribute("role"),
    expanded: input && input.getAttribute("aria-expanded"),
    controls: input && input.getAttribute("aria-controls"),
    activedescendant: input && input.getAttribute("aria-activedescendant"),
    listRole: document.getElementById("reparent-list")?.getAttribute("role"),
    options: opts.map((o) => o.dataset.name),
    active: opts.filter((o) => o.classList.contains("active")).map((o) => o.id),
    selected: opts.filter((o) => o.getAttribute("aria-selected") === "true").map((o) => o.dataset.name),
    note: document.querySelector("#modal-body .reparent-note")?.textContent || "",
    picked: document.querySelector("#modal-body .reparent-picked")?.textContent || "",
    moveDisabled: move ? move.disabled : null,
  };
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.addInitScript(() => {
      localStorage.setItem("claunch_token:/", "fixture-token");
    });
    const port = server.address().port;
    await page.goto(`http://127.0.0.1:${port}/#/s/lead`);
    await page.locator('#session-list li.sess-card[data-name="w1"]').waitFor();
    assert.deepEqual(await railTree(page, ["lead", "w1", "w2", "other"]),
      ["lead:0", "w1:1", "w2:2", "other:0"], "the fixture tree is lead > w1 > w2, other a root");

    /* ---- the candidate rule, on its own ------------------------------- */
    const cand = await page.evaluate(() => ({
      w1: reparentCandidates(sessionsCache, "w1"),
      lone: reparentCandidates([{ name: "a" }, { name: "b", parent: "a" }], "a"),
      kid: reparentCandidates([{ name: "a" }, { name: "b", parent: "a" }], "b"),
    }));
    for (const gone of ["w1", "w2", "lead", "gone", "old"]) {
      assert.ok(!cand.w1.includes(gone),
        `${gone} is not a candidate for w1 (self, its subtree, its parent, exited, archived)`);
    }
    assert.ok(cand.w1.includes("other") && cand.w1.includes("deny"), "live roots are candidates");
    assert.equal(cand.w1.length, 62, "other, deny and the sixty fillers");
    assert.deepEqual(cand.w1, [...cand.w1].sort((a, b) => a.localeCompare(b)), "sorted by name");
    assert.deepEqual(cand.lone, [], "a parent whose only other session is its child has no candidate");
    assert.deepEqual(cand.kid, [], "a child whose only other session is its parent has no candidate");

    /* ---- entry 1: the rail card's ↳ ----------------------------------- */
    const card = page.locator('#session-list li.sess-card[data-name="w1"]');
    await card.locator(".rail-name").click();
    await page.waitForFunction(() =>
      document.querySelector('#session-list li[data-name="w1"]')?.dataset.railMode === "expanded");
    const order = await card.evaluate((li) =>
      [...li.querySelector(".rail-actions").children].map((b) => b.className.split(" ")[0]));
    assert.deepEqual(order.slice(0, 3), ["sess-move", "sess-plus", "sess-pin"],
      "the ↳ sits beside the +, and the + keeps its place against the 📌");
    await card.locator(".sess-move").click();
    let d = await dialog(page);
    assert.ok(d.open, "the ↳ opens the move dialog");
    assert.equal(d.title, "Move w1 under another session");
    assert.ok(d.focused, "the filter has the keyboard");
    assert.equal(d.role, "combobox");
    assert.equal(d.controls, "reparent-list");
    assert.equal(d.listRole, "listbox");
    assert.equal(d.expanded, "true");
    assert.equal(d.options.length, 50, "the list draws at most 50 rows");
    assert.equal(d.note, "12 more — type to narrow", "and says how many more match");
    assert.equal(d.activedescendant, "reparent-opt-0", "the first row is highlighted");
    assert.equal(d.moveDisabled, true, "nothing is picked yet, so Move is off");

    // Narrow to nothing: an empty state and Move stays off.
    await page.keyboard.type("zzz");
    d = await dialog(page);
    assert.deepEqual(d.options, []);
    assert.equal(d.expanded, "false");
    assert.equal(d.activedescendant, null);
    assert.equal(d.note, 'no session matches "zzz"');
    assert.equal(d.moveDisabled, true);
    await page.keyboard.press("Enter");
    assert.equal(posts.length, 0, "Enter with nothing listed sends nothing");

    // Narrow to two, walk with the arrows, pick with Enter, move with Enter.
    await page.locator("#modal-body .reparent-input").fill("o");
    d = await dialog(page);
    assert.ok(d.options.every((n) => n.includes("o")), `every row contains "o": ${d.options}`);
    assert.ok(d.options.includes("other"));
    const otherAt = d.options.indexOf("other");
    for (let i = 0; i < otherAt; i++) await page.keyboard.press("ArrowDown");
    d = await dialog(page);
    assert.equal(d.activedescendant, `reparent-opt-${otherAt}`, "ArrowDown moves the highlight");
    assert.deepEqual(d.selected, ["other"], "and aria-selected follows it");
    await page.keyboard.press("ArrowUp");
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("Enter");
    d = await dialog(page);
    assert.ok(d.open, "the first Enter picks; it does not move");
    assert.equal(d.picked, "new parent: other");
    assert.equal(d.moveDisabled, false, "a pick turns Move on");
    assert.equal(posts.length, 0);
    await page.keyboard.press("Enter");
    await page.waitForFunction(() => document.getElementById("modal-overlay").classList.contains("hidden"));
    assert.deepEqual(posts, [{ child: "w1", body: { parent: "other" } }],
      "the second Enter posts the pick, with no actor (the operator's move)");
    await page.waitForFunction(() => {
      const names = [...document.querySelectorAll("#session-list li.sess-card")].map((li) => li.dataset.name);
      return names.indexOf("w1") === names.indexOf("other") + 1;
    });
    assert.deepEqual(await railTree(page, ["lead", "w1", "w2", "other"]),
      ["lead:0", "other:0", "w1:1", "w2:2"],
      "the rail redraws w1 (and w2 with it) under other");

    // Esc closes without a move.
    await card.locator(".sess-move").click();
    assert.ok((await dialog(page)).open);
    await page.keyboard.press("Escape");
    assert.equal((await dialog(page)).open, false, "Esc closes the dialog");
    assert.equal(posts.length, 1, "and moves nothing");

    /* ---- entry 2: the header's ↳ move, here in the ⋯ menu --------------- */
    await page.goto(`http://127.0.0.1:${port}/#/s/w2`);
    await page.locator("#term-header:not(.hidden) #term-reparent").waitFor({ state: "attached" });
    assert.equal(await page.locator("#term-reparent").isVisible(), true,
      "a wide header shows ↳ move on its row");
    // Above the phone layout (MOBILE_MQ, max-width 820px), where the desktop
    // header is the one on screen, but narrow enough that it overflows.
    await page.setViewportSize({ width: 1000, height: 1000 });
    await page.waitForFunction(() =>
      document.getElementById("term-reparent").classList.contains("toolbar-overflow"),
      null, { timeout: HARNESS_TIMEOUT });
    await page.locator("#term-more").click();
    const proxy = page.locator('#term-overflow-menu button[aria-label*="move this session under another parent"]');
    await proxy.waitFor();
    await proxy.click();
    d = await dialog(page);
    assert.ok(d.open, "the ⋯ menu's move opens the same dialog");
    assert.equal(d.title, "Move w2 under another session");
    assert.ok(!d.options.includes("w1"), "w2's own parent is not offered");

    // A refusal is shown in the daemon's own words, and the tree stays.
    await page.locator("#modal-body .reparent-input").fill("deny");
    await page.keyboard.press("Enter");
    await page.locator("#modal-actions button", { hasText: "Move" }).click();
    await page.waitForFunction(() => document.getElementById("modal-title").textContent === "Move failed");
    assert.equal(await page.locator("#modal-body").textContent(),
      "moving w2 under deny would exceed max_depth 1", "the daemon's refusal, as worded");
    assert.deepEqual(posts[1], { child: "w2", body: { parent: "deny" } });
    await page.locator("#modal-actions button", { hasText: "OK" }).click();

    // A move from the menu that the daemon takes.
    await page.locator("#term-more").click();
    await proxy.click();
    await page.locator("#modal-body .reparent-input").fill("lead");
    await page.keyboard.press("Enter");
    await page.keyboard.press("Enter");
    await page.waitForFunction(() => {
      const names = [...document.querySelectorAll("#session-list li.sess-card")].map((li) => li.dataset.name);
      return names.indexOf("w2") === names.indexOf("lead") + 1;
    });
    assert.deepEqual(posts[2], { child: "w2", body: { parent: "lead" } });
    assert.deepEqual(await railTree(page, ["lead", "w1", "w2", "other"]),
      ["lead:0", "w2:1", "other:0", "w1:1"], "the rail redraws w2 under lead");

    /* ---- an exited session offers no move ------------------------------ */
    assert.equal(await page.locator('#session-list li.sess-card[data-name="gone"] .sess-move').count(), 0,
      "an exited card draws no ↳");

    assert.deepEqual(errors, []);
    console.log("reparent_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
