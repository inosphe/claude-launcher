/* A desktop session tab stops drawing 📌 · 👁 · ✕ the moment the pointer
   leaves it (claunch-8czp7.10).

   claunch-8czp7.9 drew the three buttons on the tab the pointer last entered
   (`.revealed`, app.js wireSessionTabReveal) and kept them until the pointer
   entered another tab or left the bar. The bar has room between and around
   its tabs -- the 4px gap between two tabs, the 4px gap between two rows, the
   bar's own padding, the rule after the pinned group, the empty end of a
   row -- and a pointer resting there kept the last tab wide (th-b54b81: s6468
   stayed open while the active tab was s6451).

   Full shipped UI (index.html, app.js, style.css) with a local fixture
   daemon; the fixture is desktoptabs_browser.cjs's (17 tabs, 12 pinned). At
   1440px (2 rows) and 1000px (3 rows), for each region: enter a tab, move
   onto the region, and expect no inactive tab to stay revealed or draw a
   button. Then the case the 8czp7.9 guard exists for: a row-end tab that
   wraps when it widens keeps its buttons while the pointer stays on the
   place it was entered (no flicker), and drops them once the pointer moves
   on to empty bar. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const names = Array.from({ length: 17 }, (_, i) => `s71${String(i).padStart(2, "0")}-worker`);
const pins = names.slice(0, 12);
const sessions = names.map((name, i) => ({ name, status: i % 3 ? "exited" : "busy", cwd: "/repo", harness: "claude" }));
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "test" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: false };
    else if (url.pathname.endsWith("/capture")) data = { lines: ["Session snapshot"] };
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

/* Inactive tabs that are revealed or draw a button. */
function openTabs() {
  return [...document.querySelectorAll("#session-tabs > .session-tab:not(.active)")]
    .filter((el) => el.classList.contains("revealed")
      || [...el.querySelectorAll(":scope > button")].some((b) => getComputedStyle(b).display !== "none"))
    .map((el) => el.dataset.name);
}

/* Boxes of the bar, its tabs and its rule, as laid out now. */
function layout() {
  const box = (el) => { const r = el.getBoundingClientRect(); return { l: r.left, t: r.top, r: r.right, b: r.bottom }; };
  const bar = document.getElementById("session-tabs");
  const tabs = [...bar.querySelectorAll(":scope > .session-tab")].map((el) => ({
    name: el.dataset.name, active: el.classList.contains("active"), ...box(el),
  }));
  const sep = bar.querySelector(".session-tabs-sep");
  return { bar: box(bar), tabs, sep: sep ? box(sep) : null };
}

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 800 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    const entries = names.map((name, i) => ({ name, used: i + 1 }));
    await page.addInitScript(([entries, pins]) => {
      localStorage.setItem("claunch_token:/", "fixture-token");
      localStorage.setItem("claunch_session_tabs:/", JSON.stringify(entries));
      localStorage.setItem("claunch_session_pins:/", JSON.stringify(pins));
    }, [entries, pins]);
    await page.goto(`http://127.0.0.1:${server.address().port}/#/s/${names[16]}`);
    await page.locator(".session-tab.active").waitFor();
    const settle = () => page.waitForFunction(() => !document.getAnimations().some((a) =>
      a.playState === "running" && a.effect?.target?.closest?.("#session-tabs")));
    const away = async () => { await page.mouse.move(5, 790); await settle(); await page.waitForTimeout(40); };
    const center = (t) => ({ x: (t.l + t.r) / 2, y: (t.t + t.b) / 2 });
    // Enter `name` at its middle; returns the layout with it revealed.
    const enter = async (name) => {
      const t = (await page.evaluate(layout)).tabs.find((x) => x.name === name);
      const c = center(t);
      await page.mouse.move(c.x, c.y, { steps: 3 });
      await settle();
      return page.evaluate(layout);
    };
    const failures = [];
    const probe = async (label, name, pick) => {
      await away();
      const after = await enter(name);
      const tab = after.tabs.find((x) => x.name === name);
      const point = pick(after, tab);
      if (!point) return false;
      const hit = await page.evaluate(([x, y]) => {
        const el = document.elementFromPoint(x, y);
        return el ? (el.closest(".session-tab")?.dataset.name || el.id || el.className) : "";
      }, [point.x, point.y]);
      assert(!names.includes(hit), `${label}: the probe point (${point.x},${point.y}) lies on tab ${hit}, not between tabs`);
      await page.mouse.move(point.x, point.y, { steps: 4 });
      await settle();
      await page.waitForTimeout(60);
      await settle();
      // Dropping the tab narrows it, and the tabs after it in the row slide
      // back by the width its buttons gave up -- the next one can come to
      // rest under the pointer. Then the pointer is on that tab, and that tab
      // (only) may draw its buttons -- or not yet: Chrome sends the boundary
      // events for an element that moved under a still pointer on the next
      // move, or on its own a moment later, and both were seen here. What is
      // judged is what lies under the pointer once the bar is still: no tab
      // open off a tab, and none but the one under it.
      const under = await page.evaluate(([x, y]) => {
        const el = document.elementFromPoint(x, y)?.closest(".session-tab");
        return el && !el.classList.contains("active") ? el.dataset.name : null;
      }, [point.x, point.y]);
      const open = await page.evaluate(openTabs);
      if (open.length && JSON.stringify(open) !== JSON.stringify([under])) {
        failures.push(`${label}: pointer on ${hit} at (${Math.round(point.x)},${Math.round(point.y)}) after ${name}, now under ${under || "no tab"}; open: ${open.join(",") || "none"}`);
      }
      if (!under) bare.push(label);
      return true;
    };
    const bare = [];

    for (const width of [1440, 1000]) {
      await page.setViewportSize({ width, height: 800 });
      await away();
      const base = await page.evaluate(layout);
      const rows = [...new Set(base.tabs.map((t) => Math.round(t.t)))].sort((a, b) => a - b);
      assert(rows.length >= 2, `${width}: the fixture needs two rows (has ${rows.length})`);
      const rowOf = (t) => rows.indexOf(Math.round(t.t));
      const inactive = base.tabs.filter((t) => !t.active);
      const ran = [];
      // (a) the gap between a tab and the next one in its row.
      for (const t of inactive.slice(0, 3).concat(inactive.slice(13, 15))) {
        if (await probe(`${width} gap after`, t.name, (L, me) => {
          const next = L.tabs.filter((o) => Math.round(o.t) === Math.round(me.t) && o.l >= me.r).sort((a, b) => a.l - b.l)[0];
          if (!next || next.l - me.r < 2 || (L.sep && L.sep.l >= me.r && L.sep.r <= next.l)) return null;
          return { x: (me.r + next.l) / 2, y: (me.t + me.b) / 2 };
        })) ran.push("gap");
      }
      // (b) the gap between two rows, under a first-row tab.
      for (const t of inactive.filter((x) => rowOf(x) === 0).slice(1, 3)) {
        if (await probe(`${width} row gap`, t.name, (L, me) => {
          const below = L.tabs.filter((o) => o.t > me.b).sort((a, b) => a.t - b.t)[0];
          if (!below || below.t - me.b < 2) return null;
          return { x: (me.l + me.r) / 2, y: (me.b + below.t) / 2 };
        })) ran.push("row gap");
      }
      // (c) the bar's padding: above a first-row tab, left of a row's first tab,
      // below a last-row tab.
      const first = inactive.find((x) => rowOf(x) === 0);
      if (await probe(`${width} top padding`, first.name, (L, me) => ({ x: (me.l + me.r) / 2, y: (L.bar.t + me.t) / 2 }))) ran.push("top pad");
      if (await probe(`${width} left padding`, first.name, (L, me) => ({ x: (L.bar.l + me.l) / 2, y: (me.t + me.b) / 2 }))) ran.push("left pad");
      const last = inactive.filter((x) => rowOf(x) === rows.length - 1)[0];
      if (last && await probe(`${width} bottom padding`, last.name, (L, me) => ({ x: (me.l + me.r) / 2, y: (me.b + L.bar.b - 1) / 2 }))) ran.push("bottom pad");
      // (d) the rule after the pinned group, from the last pinned tab.
      if (await probe(`${width} rule`, pins[11], (L) => L.sep && { x: (L.sep.l + L.sep.r) / 2, y: (L.sep.t + L.sep.b) / 2 })) ran.push("rule");
      // (e) the empty end of the first row, from its last tab.
      const ends = inactive.filter((x, i) => rowOf(x) === 0 && !inactive.slice(i + 1).some((o) => rowOf(o) === 0));
      if (await probe(`${width} row end`, ends[0].name, (L, me) => {
        const rowEnd = Math.max(...L.tabs.filter((o) => Math.round(o.t) === Math.round(me.t)).map((o) => o.r));
        if (L.bar.r - 8 - rowEnd < 6) return null;
        return { x: (rowEnd + L.bar.r - 8) / 2, y: (me.t + me.b) / 2 };
      })) ran.push("row end");
      console.log(`${width}px: ${rows.length} rows; probed ${ran.join(", ")}`);
      // Every region but the gap after a tab and the rule (where the next tab
      // slides under the pointer) leaves the pointer on bare bar, so those
      // probes measure the drop itself.
      for (const need of ["row gap", "top padding", "left padding"]) {
        assert(bare.some((l) => l === `${width} ${need}`), `${width}: the ${need} probe ended on bare bar`);
      }
      for (const need of ["gap", "row gap", "top pad", "left pad", "rule"]) assert(ran.includes(need), `${width}: probed ${need}`);
    }

    // (f) a row-end tab that wraps when it widens: entered at its right end,
    // it moves to the next row and the pointer is left on the place it was
    // entered. It stays revealed there (otherwise it narrows back under the
    // pointer, widens again, and flickers -- desktoptabs_browser.cjs (6)), and
    // lets go as soon as the pointer moves off that place onto empty bar.
    let wrapped = null;
    for (let width = 840; width <= 1440 && !wrapped; width += 12) {
      await page.setViewportSize({ width, height: 800 });
      await away();
      const L = await page.evaluate(layout);
      const rows = [...new Set(L.tabs.map((t) => Math.round(t.t)))].sort((a, b) => a - b);
      for (let i = 0; i < L.tabs.length - 1 && !wrapped; i++) {
        const t = L.tabs[i];
        if (t.active || Math.round(L.tabs[i + 1].t) === Math.round(t.t) || t.r >= width - 2) continue;
        await page.mouse.move(t.r - 3, (t.t + t.b) / 2, { steps: 3 });
        await settle();
        const now = (await page.evaluate(layout)).tabs.find((x) => x.name === t.name);
        if (Math.round(now.t) !== Math.round(t.t)) wrapped = { width, name: t.name, home: t, rows };
        else await away();
      }
    }
    assert(wrapped, "found a row-end tab that wraps when it widens");
    const { name: wname, home } = wrapped;
    const seen = new Set();
    for (let k = 0; k < 8; k++) {
      await page.waitForTimeout(20);
      seen.add(JSON.stringify(await page.evaluate(openTabs)));
    }
    assert.deepEqual([...seen], [JSON.stringify([wname])], `${wrapped.width}px: ${wname} stays revealed, steadily, while the pointer rests where it was entered`);
    // Off its old place, to the right along the same row: empty bar.
    const barR = (await page.evaluate(layout)).bar.r;
    const x = Math.min(home.r + 10, barR - 9);
    assert(x > home.r + 2, `${wrapped.width}px: room right of ${wname}'s old place`);
    await page.mouse.move(x, (home.t + home.b) / 2, { steps: 3 });
    await settle();
    await page.waitForTimeout(60);
    const open = await page.evaluate(openTabs);
    if (open.length) failures.push(`${wrapped.width}px wrapped ${wname}: pointer moved past its old place; still open: ${open.join(",")}`);

    assert.deepEqual(failures, [], "no inactive tab stays open while the pointer is off every tab");
    assert.deepEqual(errors, []);
    console.log("desktoptabs leave browser checks passed");
  } finally { await browser.close(); await new Promise((resolve) => server.close(resolve)); }
})().catch((e) => { console.error(e); process.exitCode = 1; server.close(); });
