/* The home page's Mesh card on a narrow screen (claunch-xwmw2, and what it
   says since claunch-gmjd2).

   The card used to be one subtitle joining every mesh's name; with hundreds
   of `parent-<id>` meshes it ran past the bottom of the screen. Then it was
   a count, the first six names and a "+N more" button — which on a fleet of
   thousands still read "+3984 more" and never said which meshes had anybody
   in them. Since claunch-gmjd2 the names are only the meshes whose local
   members are still alive (the roster's own running/remote/hold/delayed/
   paused rule), and the ended ones are a count line. This harness serves 300
   meshes — 296 of them dead — and measures the card where the home page is
   on screen: the report's screen (a folding phone's inner screen held
   sideways, about 890 x 626 CSS px) and the narrowest desktop layout
   (821 px; at 820 px and below the phone layout shows the rail in place of
   the home page, app.js syncLayout, so the card is not drawn there — the
   465 px outer screen included). It pins:

   - the card counts live meshes and says how many ended ones it left out;
   - the collapsed card is shorter than the viewport and lists six names,
     all of them live;
   - a mesh whose only member is a killed session is not among them;
   - the button is a 44 px touch target and pressing it stays on the home
     page (only the card's head is a link);
   - opened, every live name is in the list and the card is still shorter
     than the viewport; the open state survives a re-render (the dashboard
     poll re-renders the home page);
   - the opened list keeps its scroll position (by the row in view, so a mesh
     added above does not move it) and the button keeps the focus across a
     re-render and a press;
   - pressing it again folds the list back to six;
   - the head still links to #/mesh. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

// 300 meshes: the first four have a live member, the rest do not. The
// daemon answers "live" per mesh (`live_members`, claunch-gmjd2); the page
// only prints it, so this fixture says what the daemon would say.
const LIVE = 4;
const MESHES = Array.from({ length: 300 }, (_, i) => ({
  name: `parent-${(0x0023c5d1dc80 + i * 7919).toString(16).padStart(12, "0")}`,
  member_count: 1,
  members: [{ session: `s${1000 + i}`, handle: `w${i}`, role: "worker", local: true }],
  live_members: i < LIVE ? 1 : 0,
  roles: {},
}));
// The session poll only ever answers running records (`state=current` on a
// rail read), so a paused member is NOT here. The card must still call its
// mesh live: if it falls back to guessing from this cache it would count
// s1002 as ended and the "4 meshes with a live member" line would read 3.
const SESSIONS = [
  { name: "s1000", status: "idle" },
  { name: "s1001", status: "busy" },
  { name: "s1021", status: "idle" },
];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions: SESSIONS, llm_configured: false };
    else if (url.pathname === "/api/mesh") data = { meshes: MESHES, outgoing: [] };
    else if (/^\/api\/(profiles|workspaces|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
    return res.end(JSON.stringify(data));
  }
  const file = path.join(root, url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, ""));
  try {
    res.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript"
      : file.endsWith(".css") ? "text/css" : "text/html");
    res.end(fs.readFileSync(file));
  } catch { res.statusCode = 404; res.end(); }
});

async function measure(browser, viewport) {
  const tag = `${viewport.width}x${viewport.height}`;
  const page = await browser.newPage({ viewport, reducedMotion: "reduce", hasTouch: true });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.addInitScript(() => localStorage.setItem("claunch_token:/", "fixture-token"));
  await page.goto(`http://127.0.0.1:${server.address().port}/#/`);
  await page.waitForFunction(() => booted === true, null, { timeout: HARNESS_TIMEOUT });
  // The mesh poll fills meshCache and the session poll fills sessionsCache on
  // their own clocks; set both from the fixture so the card is measured on
  // the 300 meshes and the 300 member records, then re-render.
  await page.evaluate(([meshes, sessions]) => {
    meshCache = meshes;
    sessionsCache = sessions;
    renderHome();
  }, [MESHES, SESSIONS]);

  const card = () => page.evaluate(() => {
    const c = document.querySelector("#home-view .home-mesh");
    if (!c) return null;
    const box = c.getBoundingClientRect();
    const more = c.querySelector(".home-mesh-more");
    const list = c.querySelector(".home-mesh-list");
    const head = c.querySelector("a.home-card-head");
    const items = [...c.querySelectorAll(".home-mesh-item")];
    return {
      height: Math.round(box.height),
      viewport: window.innerHeight,
      items: items.length,
      names: items.map((li) => li.title),
      subs: [...c.querySelectorAll(".home-sub")].map((p) => p.textContent),
      more: more ? { text: more.textContent, h: Math.round(more.getBoundingClientRect().height),
                     expanded: more.getAttribute("aria-expanded") } : null,
      listScrolls: list ? list.scrollHeight > list.clientHeight : false,
      scrollTop: list ? Math.round(list.scrollTop) : null,
      topRow: list ? (() => {
        const lt = list.getBoundingClientRect().top;
        const row = [...list.children].find((li) => li.getBoundingClientRect().bottom > lt + 1);
        return row ? row.title : null;
      })() : null,
      focused: !!(more && document.activeElement === more),
      head: head ? head.getAttribute("href") : null,
      anchorAround: !!c.closest("a"),
      hash: location.hash,
    };
  });
  const at = (c) => `${tag}: ${JSON.stringify(c)}`;

  let c = await card();
  assert.ok(c, `${tag}: the home page has a Mesh card`);
  assert.ok(c.height > 0, `the card is on screen at ${at(c)}`);
  assert.equal(c.subs[0], "4 meshes with a live member · 296 ended",
    `the card counts live meshes and the ended ones at ${at(c)}`);
  assert.ok(c.subs.some((s) => /296 meshes have only ended members/.test(s || "")),
    `the card names what it left out at ${at(c)}`);
  assert.equal(c.items, LIVE, `collapsed, every live name at ${at(c)}`);
  assert.ok(!c.more, `four live meshes: nothing hidden, no button at ${at(c)}`);
  assert.equal(c.height < c.viewport, true, `collapsed, the card fits the screen at ${at(c)}`);
  assert.equal(c.head, "#/mesh", "the head still leads to the Mesh page");
  assert.equal(c.anchorAround, false, "the card is not inside a link");

  // The dead meshes are not rows, and the card took the daemon's word: this
  // fixture's dead members are not in the session cache either, so a card
  // judging from the cache instead of `live_members` would have called every
  // one of them live (the row it used to read, claunch-gmjd2 review).
  const deadNames = MESHES.slice(LIVE).map((m) => m.name);
  for (const name of deadNames.slice(0, 5)) {
    assert.ok(!c.names.includes(name), `${name} has only an ended member and is not a row at ${at(c)}`);
  }

  // More live meshes than the cap: the button opens the rest, and it is a
  // touch target that stays on the page. The server says every mesh is live;
  // the session cache says nothing about them -- the count must follow the
  // server (claunch-gmjd2 review point 3).
  const everyLive = MESHES.map((m) => ({ ...m, live_members: 1 }));
  await page.evaluate(([meshes, sessions]) => {
    meshCache = meshes;
    sessionsCache = sessions;
    renderHome();
  }, [everyLive, SESSIONS]);
  c = await card();
  assert.equal(c.items, 6, `collapsed, six names at ${at(c)}`);
  assert.ok(c.more, `${tag}: a button opens the rest`);
  assert.equal(c.more.text, "+294 more", `the button counts what is hidden at ${at(c)}`);
  assert.equal(c.more.expanded, "false");
  assert.ok(c.more.h >= 44, `the button is a 44px touch target at ${at(c)}`);

  await page.locator("#home-view .home-mesh-more").click();
  c = await card();
  assert.equal(c.hash, "#/", `pressing the button stays on the home page at ${at(c)}`);
  assert.equal(c.items, 300, `opened, every name is listed at ${at(c)}`);
  assert.equal(c.more.expanded, "true");
  assert.equal(c.more.text, "Show fewer");
  assert.ok(c.listScrolls, `the opened list scrolls in its own cap at ${at(c)}`);
  assert.ok(c.height < c.viewport, `opened, the card still fits the screen at ${at(c)}`);

  assert.ok(c.focused, `the pressed button keeps the focus at ${at(c)}`);

  // The poll re-renders the home page; the opened list stays open, scrolled
  // where it was, with the focus still on the button.
  await page.evaluate(() => { document.querySelector("#home-view .home-mesh-list").scrollTop = 2000; });
  const before = await card();
  await page.evaluate(() => renderHome());
  c = await card();
  assert.equal(c.items, 300, `a re-render keeps it open at ${at(c)}`);
  assert.ok(before.scrollTop > 0, `the list scrolled before the re-render at ${at(before)}`);
  assert.equal(c.scrollTop, before.scrollTop, `a re-render keeps the scroll position at ${at(c)}`);
  assert.equal(c.topRow, before.topRow, `a re-render keeps the row in view at ${at(c)}`);
  assert.ok(c.focused, `a re-render keeps the focus on the button at ${at(c)}`);

  // A mesh appears above the row in view between two renders: the same row
  // stays in view (restored by name, not by pixels).
  await page.evaluate((meshes) => {
    meshCache = [{ name: "parent-000000000000", member_count: 2, members: [], live_members: 1, roles: {} }, ...meshes];
    renderHome();
  }, everyLive);
  c = await card();
  assert.equal(c.topRow, before.topRow, `a mesh added above keeps the same row in view at ${at(c)}`);
  assert.ok(c.scrollTop > before.scrollTop, `the list moved down by the added row at ${at(c)}`);
  await page.evaluate((meshes) => { meshCache = meshes; renderHome(); }, everyLive);

  // Safari does not focus a button on a mouse press; model that with a
  // click that moves no focus, so the focus asserted after it is the page's.
  await page.evaluate(() => {
    document.activeElement && document.activeElement.blur();
    document.querySelector("#home-view .home-mesh-more").click();
  });
  c = await card();
  assert.equal(c.items, 6, `pressing again folds it back at ${at(c)}`);
  assert.equal(c.more.text, "+294 more");
  assert.ok(c.focused, `folding keeps the focus on the button at ${at(c)}`);

  // A few live meshes: no button, every name shown.
  await page.evaluate(([meshes, sessions]) => {
    meshCache = meshes.slice(0, 3);
    sessionsCache = sessions.slice(0, 3);
    renderHome();
  }, [everyLive, SESSIONS]);
  c = await card();
  assert.equal(c.items, 3);
  assert.equal(c.more, null, `nothing hidden, no button at ${at(c)}`);
  assert.equal(c.subs[0], "3 meshes with a live member");

  // The server flips one mesh between two polls (a member resumes, or ends):
  // the card follows the answer, not a cache it happened to hold
  // (claunch-gmjd2 review point 1 -- a 304 that froze this was the bug).
  const flipped = everyLive.map((m, i) => ({ ...m, live_members: i === 0 ? 0 : 1 }));
  await page.evaluate((meshes) => { meshCache = meshes; renderHome(); }, flipped);
  c = await card();
  assert.equal(c.subs[0], "299 meshes with a live member · 1 ended",
    `a mesh the server reports ended moves to the count at ${at(c)}`);
  assert.ok(!c.names.includes(MESHES[0].name),
    `the mesh the server reports ended is not a row at ${at(c)}`);

  // An older daemon sends no `live_members` at all; the card then falls back
  // to the session cache, and that path is a different rule — it must still
  // call a member whose record is absent ended, and it must build its set
  // ONCE for the split (a per-mesh rebuild was 904 ms a poll at 3,997 meshes,
  // claunch-gmjd2 review).
  const noServerField = MESHES.map((m) => { const c2 = { ...m }; delete c2.live_members; return c2; });
  const fallback = await page.evaluate(([meshes, sessions]) => {
    meshCache = meshes;
    sessionsCache = sessions;
    let built = 0;
    const real = homeMeshLiveSet;
    homeMeshLiveSet = function () { built += 1; return real(); };
    renderHome();
    homeMeshLiveSet = real;
    const card = document.querySelector("#home-view .home-mesh");
    return {
      built,
      subs: [...card.querySelectorAll(".home-sub")].map((p) => p.textContent),
      names: [...card.querySelectorAll(".home-mesh-item")].map((li) => li.title),
    };
  }, [noServerField, SESSIONS]);
  assert.equal(fallback.subs[0], "3 meshes with a live member · 297 ended",
    `without the server field the card judges by the cache, and an absent record is ended: ${JSON.stringify(fallback)}`);
  assert.equal(fallback.built, 1,
    `the fallback set is built once for the whole split, not once per mesh: ${JSON.stringify(fallback)}`);
  assert.ok(!fallback.names.includes(MESHES[2].name),
    `s1002 is in no session record, so its mesh is ended on the fallback path: ${JSON.stringify(fallback)}`);

  assert.deepEqual(errors, [], `${tag}: no page errors: ${errors.join(" | ")}`);
  await page.close();
}

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    await measure(browser, { width: 890, height: 626 });
    await measure(browser, { width: 821, height: 600 });
    console.log("meshcard_browser: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
