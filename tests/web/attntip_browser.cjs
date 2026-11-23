/* The attention path panel's theme and tooltips against the real dashboard
   (claunch-5cijd.20).

   Serves the shipped static/index.html (theme.js, app.js, attnpanel.js,
   ctxsum/path.js, ctxsum/path.css) against a fixture of the reads the
   picture makes and the session poll (/api/sessions, where the briefing
   digest comes from). The control socket is refused: the panel polls.
   Measured:
     1. theme (d20-theme): the panel follows the dashboard's switch and is
        left out of theme.js's inversion -- on the light dashboard the
        panel's background is path.css's light value (#f6f7f9), on the dark
        one its dark value (#12151b); text, muted and faint text keep their
        contrast against it in both; a switch made while the panel is open
        repaints it and the pinned tooltip;
     2. one tooltip per kind (d20-tip-shell): session, node, wait, ref, life
        (spawn and exit), gap, group, folded each show their renderer's
        fields, and no element of the picture carries an SVG <title> any
        more except the jump marks;
     3. the session tooltip (d20-brief): the briefing digest in the session
        tab's order (one_line, goal, now, progress); with no briefing the
        opening task's first line and the issue id; a session the poll has
        not listed says so;
     4. trigger (d20-tip-trigger): hover shows after the delay, leaving hides;
        keyboard focus shows at once; a click or Enter pins (it stays while
        the pointer leaves), Escape and a press outside close it;
     5. bounds: every tooltip lies inside the window, also for elements at
        the window's right and bottom edges;
     6. the picture's own clicks are unchanged: a jump mark still moves the
        view to its other row and pins no tooltip; the condensed mark still
        opens its list. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml" };
const NOW = Math.floor(Date.now() / 1000);

let id = 0;
const ev = (at, kind, session, extra = {}) => ({ id: ++id, at, kind, session, pane: "", ref: `s:${session}`, refs: [],
  src: kind === "session.spawn" || kind === "session.exit" ? "daemon" : "dashboard", ...extra });
// six root rows visited in turn, then a move from the first to the last:
// JUMP_ROWS (5) rows apart, so it is drawn as a pair of jump marks
const ROOTS = ["r0", "r1", "r2", "r3", "r4", "r5"];
const EVENTS = [
  ev(NOW - 3000, "session.open", "s100"),
  ev(NOW - 2990, "session.spawn", "s100-a", { refs: ["parent:s100"] }),
  ev(NOW - 2980, "session.spawn", "s100-z", { refs: ["parent:s100"] }),   // never visited: folds into s100
  ev(NOW - 2900, "session.open", "s100-a"),
  ev(NOW - 2850, "terminal.input", "s100-a", { pane: "terminal" }),
  ev(NOW - 2800, "respond", "s100-a", { pane: "gate" }),
  ev(NOW - 2750, "session.open", "s200"),
  ev(NOW - 2700, "session.spawn", "s200-b", { refs: ["parent:s200"] }),
  ev(NOW - 2650, "session.open", "s200-b"),
  ev(NOW - 2600, "session.exit", "s200-b"),
  // a silence longer than IDLE_GAP (600 s): a gap
  ...ROOTS.map((s, k) => ev(NOW - 1200 + k * 30, "session.open", s)),
  ev(NOW - 950, "session.open", "r0"),
  ev(NOW - 900, "session.open", "r5"),
  ev(NOW - 120, "session.open", "s100"),
];
const EDGES = [
  { at: NOW - 2989, from: "session:s100", rel: "spawned", to: "session:s100-a", src: "code", conf: null },
  { at: NOW - 2699, from: "session:s200", rel: "spawned", to: "session:s200-b", src: "code", conf: null },
  { at: NOW - 2620, from: "session:s200-b", rel: "blocks", to: "session:s200", src: "model", conf: 0.7, quote: "s200-b가 s200을 막음" },
];
const iso = (t) => new Date(t * 1000).toISOString();
const TIMELINE = { sessions: {}, events: [], spans: [], decisions: [
  // two open waits a second apart on one row: one mark of two (group)
  { key: "w1", session: "s100-a", source: "gate", title: "착지 승인", t: iso(NOW - 2840), t_close: null, state: "open" },
  { key: "w2", session: "s100-a", source: "thread", title: "디자인 질문", t: iso(NOW - 2839), t_close: null, state: "open" },
  // one alone on another row (wait)
  { key: "w3", session: "s200", source: "qa", title: "범위 확인", t: iso(NOW - 2740), t_close: iso(NOW - 1900), state: "closed" },
] };
const SESSIONS = [
  { name: "s100", status: "running", issue: "claunch-x1", task: "대시보드 정리\n둘째 줄",
    briefing: { one_line: "대시보드 테마 정리", goal: "light theme 대비", now: "캡처 중", progress: "절반", state: "working" } },
  { name: "s100-a", status: "running", parent: "s100", issue: "claunch-x2", task: "툴팁 하네스 작성\n자세한 설명" },
  { name: "s100-z", status: "running", parent: "s100", briefing: { one_line: "접힌 세션의 한 줄" } },
  ...ROOTS.map((name) => ({ name, status: "running" })),
];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  const p = url.pathname;
  const json = (obj, status = 200) => { res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" }); res.end(JSON.stringify(obj)); };
  if (p.startsWith("/api/")) {
    const since = Number(url.searchParams.get("since")), until = Number(url.searchParams.get("until"));
    if (p === "/api/daemon") return json({ version: "fixture", boot_id: "test", uptime: 60 });
    if (p === "/api/sessions") return json({ sessions: SESSIONS, llm_configured: false });
    if (p === "/api/attention/events") return json({ since, until, events: EVENTS.filter((e) => e.at >= since && e.at <= until), truncated: false });
    if (p === "/api/refgraph/edges") return json({ edges: EDGES, nodes: {}, owners: {} });
    if (p === "/api/refgraph/stats") return json({ edges: { code: { spawned: 2 }, model: { blocks: 1 } }, unresolved: [] });
    if (p === "/api/timeline/view") return json(TIMELINE);
    return json({}, 404);
  }
  const rel = p === "/" ? "index.html" : p.replace(/^\/static\//, "");
  const file = path.join(root, rel);
  if (!file.startsWith(root) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404); res.end(); return; }
  res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
  res.end(fs.readFileSync(file));
});
server.on("upgrade", (req, sock) => { sock.end("HTTP/1.1 503 Service Unavailable\r\n\r\n"); });

/* WCAG relative luminance contrast of two rgb() strings */
function contrast(a, b) {
  const lum = (s) => {
    const [r, g, bl] = s.match(/[\d.]+/g).slice(0, 3).map(Number).map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * bl;
  };
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (x + 0.05) / (y + 0.05);
}

(async () => {
  await safeListen(server);
  const base = `http://127.0.0.1:${server.address().port}/`;
  const browser = budgeted(await chromium.launch({ headless: true }));
  const errors = [];
  try {
    const VW = 1300, VH = 860;
    const ctx = await browser.newContext({ viewport: { width: VW, height: VH } });
    await ctx.addInitScript(() => {
      try {
        localStorage.setItem("claunch_token:/", "fixture-token");
        localStorage.setItem("claunch.ctxsum.path", JSON.stringify({ range: 3, rels: ["spawned", "blocks"] }));
        if (!sessionStorage.getItem("attntip.seeded")) {
          sessionStorage.setItem("attntip.seeded", "1");
          localStorage.setItem("claunch.theme", "dark");
          localStorage.setItem("claunch.attnpanel", JSON.stringify({ open: true, max: true, min: false, x: 8, y: 8, w: 900, h: 600 }));
        }
      } catch { /* */ }
    });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`${base}#/`);
    await page.waitForFunction(() => typeof booted !== "undefined" && booted === true, null, { timeout: HARNESS_TIMEOUT });
    await page.waitForFunction(() => typeof sessionsCache !== "undefined" && sessionsCache.some((s) => s.name === "s100"), null, { timeout: HARNESS_TIMEOUT });
    const drawn = () => page.waitForFunction(() => {
      const b = document.querySelector("#attn-panel .attn-panel-body");
      const c = globalThis.AttnPanel && AttnPanel.controller();
      return b && b.dataset.booted === "1" && c && c.st.busy === 0 && !!b.querySelector("#ap-chart .node");
    }, null, { timeout: HARNESS_TIMEOUT });
    await drawn();

    // ---- 1. theme -------------------------------------------------------
    const palette = () => page.evaluate(() => {
      const b = document.querySelector("#attn-panel .attn-panel-body");
      const probe = (cls) => { const e = document.createElement("span"); e.className = cls; b.appendChild(e); const c = getComputedStyle(e).color; e.remove(); return c; };
      const faint = getComputedStyle(b.querySelector(".tick text")).fill;
      return { theme: document.documentElement.dataset.theme, bg: getComputedStyle(b).backgroundColor, text: getComputedStyle(b).color, muted: probe("muted"), faint };
    });
    const dark = await palette();
    assert.equal(dark.theme, "dark");
    assert.equal(dark.bg, "rgb(18, 21, 27)", "dark: path.css's dark --bg");
    await page.evaluate(() => claunchTheme.set("light"));
    const light = await palette();
    assert.equal(light.theme, "light");
    assert.equal(light.bg, "rgb(246, 247, 249)", "light: path.css's light --bg, not theme.js's inversion of it");
    for (const [name, p] of [["dark", dark], ["light", light]]) {
      assert.ok(contrast(p.text, p.bg) >= 7, `${name} text contrast ${contrast(p.text, p.bg).toFixed(2)}`);
      assert.ok(contrast(p.muted, p.bg) >= 4.5, `${name} muted contrast ${contrast(p.muted, p.bg).toFixed(2)}`);
      assert.ok(contrast(p.faint, p.bg) >= 3, `${name} faint contrast ${contrast(p.faint, p.bg).toFixed(2)}`);
    }

    // ---- 2./3. one tooltip per kind ------------------------------------
    assert.deepEqual(await page.$$eval("#attn-panel svg title", (ts) => [...new Set(ts.map((t) => t.parentNode.getAttribute("class").split(" ")[0]))]), ["jump"],
      "only the jump marks keep an SVG <title>");
    const kinds = await page.$$eval("#attn-panel [data-tip-kind]", (es) => [...new Set(es.map((e) => e.dataset.tipKind))].sort());
    assert.deepEqual(kinds, ["folded", "gap", "group", "life", "node", "ref", "session", "wait"], "the eight kinds are drawn");
    const tipOf = async (sel) => {
      await page.mouse.move(1, 1);
      await page.waitForFunction(() => !document.querySelector("#ap-tip"));
      const el = await page.$(sel);
      assert.ok(el, `no element ${sel}`);
      await el.scrollIntoViewIfNeeded();
      await el.hover({ force: true });
      await page.waitForSelector("#ap-tip", { timeout: HARNESS_TIMEOUT });
      return page.$eval("#ap-tip", (t) => {
        const r = t.getBoundingClientRect();
        return { kind: t.dataset.kind, text: t.textContent, pinned: t.classList.contains("pinned"), box: [r.left, r.top, r.right, r.bottom], vw: innerWidth, vh: innerHeight };
      });
    };
    const inside = (t, what) => {
      const [l, tp, r, b] = t.box;
      assert.ok(l >= 0 && tp >= 0 && r <= t.vw && b <= t.vh, `${what}: tooltip ${t.box.map(Math.round)} inside ${t.vw}x${t.vh}`);
    };
    const S = (name) => `#attn-panel svg.names text.lane-name[data-session="${name}"]`;

    let t = await tipOf(S("s100"));
    assert.equal(t.kind, "session"); inside(t, "session s100");
    assert.match(t.text, /briefing · working대시보드 테마 정리goallight theme 대비now캡처 중progress절반/, "s100: the digest in one_line, goal, now, progress order");
    assert.match(t.text, /이슈claunch-x1/);
    t = await tipOf(S("s100-a"));
    assert.match(t.text, /이슈claunch-x2/, "s100-a: the issue in the record's lines");
    assert.match(t.text, /briefing 없음태스크툴팁 하네스 작성누르면 고정$/, "s100-a: no briefing, the task's first line (the issue is not repeated)");
    assert.doesNotMatch(t.text, /자세한 설명/, "only the task's first line");
    t = await tipOf(S("s200"));
    assert.match(t.text, /세션 목록에 이 세션의 기록이 없습니다/, "s200 is not on the poll");

    t = await tipOf('#attn-panel g.node[data-shape="irreversible"]');
    assert.equal(t.kind, "node"); inside(t, "node");
    assert.match(t.text, /^되돌릴 수 없는 승인/); assert.match(t.text, /세션s100-a/);
    const label = await page.$eval('#attn-panel g.node[data-shape="irreversible"]', () => document.querySelector("#ap-tip .tip-title").textContent);
    assert.equal(await page.$$eval("#ap-tip .tip-body", (ps, l) => ps.filter((p) => p.textContent === l).length, label), 0, "the label is not repeated as the body");
    t = await tipOf('#attn-panel g.mark[data-tip-kind="wait"]');
    assert.match(t.text, /^대기QA시작\d\d:\d\d지속14분세션s200범위 확인/);
    t = await tipOf('#attn-panel g.mark[data-tip-kind="ref"]');
    assert.match(t.text, /^참조s200-b blocks s200/); assert.match(t.text, /출처모델 추정확신도70%/); assert.match(t.text, /s200-b가 s200을 막음/);
    t = await tipOf('#attn-panel g.mark[data-tip-kind="group"]');
    assert.match(t.text, /^겹친 표식2건/); assert.match(t.text, /착지 승인/); assert.match(t.text, /디자인 질문/);
    t = await tipOf('#attn-panel path.fork[data-tip-kind="life"]');
    assert.match(t.text, /^spawn(s100 → s100-a|s200 → s200-b)/);
    t = await tipOf('#attn-panel line.exit[data-tip-kind="life"]');
    assert.match(t.text, /^세션 종료s200-b시각\d\d:\d\d/);
    t = await tipOf('#attn-panel g.mark.mk-spawn[data-tip-kind="life"]');
    assert.match(t.text, /^spawns100 → s100-z/);
    t = await tipOf('#attn-panel g.gap[data-tip-kind="gap"]');
    assert.match(t.text, /^공백(\d+시간 )?\d+분구간\d\d:\d\d–\d\d:\d\d/);
    t = await tipOf('#attn-panel text.folded-n');
    assert.match(t.text, /^접힌 세션1개/); assert.match(t.text, /s100-z 접힌 세션의 한 줄/);

    // ---- 4. trigger -----------------------------------------------------
    await page.mouse.move(1, 1);
    await page.waitForFunction(() => !document.querySelector("#ap-tip"));
    const s100 = await page.$(S("s100"));
    await s100.hover({ force: true });
    assert.equal(await page.$("#ap-tip"), null, "not at once on hover (the delay)");
    await page.waitForSelector("#ap-tip");
    await page.mouse.move(1, 1);
    await page.waitForFunction(() => !document.querySelector("#ap-tip"), null, { timeout: HARNESS_TIMEOUT });
    await page.focus('#attn-panel g.node[data-shape="read"]');
    assert.equal(await page.$eval("#ap-tip", (e) => e.dataset.kind), "node", "focus shows at once");
    await page.keyboard.press("Enter");
    assert.equal(await page.$eval("#ap-tip", (e) => e.classList.contains("pinned")), true, "Enter pins");
    await page.keyboard.press("Escape");
    assert.equal(await page.$("#ap-tip"), null, "Escape closes");
    await s100.click({ force: true });
    assert.equal(await page.$eval("#ap-tip", (e) => e.classList.contains("pinned")), true, "a click pins");
    await page.mouse.move(5, 5);
    await page.waitForTimeout(400);
    assert.ok(await page.$("#ap-tip"), "a pinned tooltip stays when the pointer leaves");
    // the theme switched while it is pinned: the panel and the tooltip repaint
    const tipBg = () => page.$eval("#ap-tip", (e) => getComputedStyle(e).backgroundColor);
    assert.equal(await tipBg(), "rgb(255, 255, 255)", "light tooltip: --surface");
    await page.evaluate(() => claunchTheme.set("dark"));
    assert.equal(await tipBg(), "rgb(26, 30, 38)", "dark tooltip: --surface");
    assert.equal((await palette()).bg, "rgb(18, 21, 27)", "back to dark");
    await page.evaluate(() => claunchTheme.set("light"));
    await page.mouse.click(VW / 2, 3);   // outside the panel: the dashboard's header strip
    await page.waitForFunction(() => !document.querySelector("#ap-tip"));

    // ---- 6. the picture's own clicks -----------------------------------
    const jump = await page.$("#attn-panel g.jump");
    assert.ok(jump, "the fixture draws a jump mark");
    const to = await jump.evaluate((g) => g.dataset.to);
    await jump.scrollIntoViewIfNeeded();
    await jump.click({ force: true });
    await page.waitForFunction(() => { const c = AttnPanel.controller(); return c && c.st.jumped; });
    assert.equal(await page.evaluate(() => AttnPanel.controller().st.jumped.to), to, "a jump mark still goes to its other row");
    assert.equal(await page.$("#ap-tip.pinned"), null, "and pins no tooltip");
    const dense = await page.$("#attn-panel g.jump-dense");
    if (dense) {
      await dense.click({ force: true });
      assert.ok(await page.$("#ap-jump-pop"), "the condensed mark still opens its list");
      await page.keyboard.press("Escape");
    }

    // ---- 5. bounds at the window's edges --------------------------------
    // the panel unmaximized in the bottom-right corner: the elements shown nearest the right and the bottom edge
    // get a tooltip that has no room on that side
    await page.evaluate(([vw, vh]) => { Object.assign(AttnPanel.state, { x: vw - 568, y: vh - 328, w: 560, h: 320 }); AttnPanel.setMax(false); }, [VW, VH]);
    await page.waitForTimeout(300);
    await drawn();
    const rect = await page.$eval("#attn-panel", (e) => { const r = e.getBoundingClientRect(); return [r.right, r.bottom]; });
    assert.ok(rect[0] <= VW && rect[1] <= VH && rect[0] > VW - 40 && rect[1] > VH - 40, `the panel sits at the corner: ${rect}`);
    // scrolled to the bottom so the last rows sit at the window's bottom edge
    await page.evaluate(() => { const b = document.querySelector("#attn-panel .attn-panel-body"); b.scrollTop = b.scrollHeight; });
    const edges = await page.evaluate(() => {
      const body = document.querySelector("#attn-panel .attn-panel-body").getBoundingClientRect();
      const seen = [...document.querySelectorAll("#attn-panel [data-tip]")].map((e, i) => ({ i, r: e.getBoundingClientRect() }))
        .filter(({ r }) => r.width > 0 && r.left >= body.left && r.right <= body.right && r.top >= body.top && r.bottom <= body.bottom);
      const pick = (f) => seen.reduce((a, b) => (f(b) > f(a) ? b : a)).i;
      return { right: pick((x) => x.r.right), bottom: pick((x) => x.r.bottom), vw: innerWidth, vh: innerHeight };
    });
    for (const [side, i] of [["right", edges.right], ["bottom", edges.bottom]]) {
      await page.evaluate((k) => document.querySelectorAll("#attn-panel [data-tip]")[k].focus({ preventScroll: true }), i);
      await page.keyboard.press("Enter");
      await page.waitForSelector("#ap-tip.pinned");
      const got = await page.$eval("#ap-tip", (tt) => { const r = tt.getBoundingClientRect(); return { box: [r.left, r.top, r.right, r.bottom], vw: innerWidth, vh: innerHeight }; });
      const el = await page.evaluate((k) => { const r = document.querySelectorAll("#attn-panel [data-tip]")[k].getBoundingClientRect(); return [r.left, r.bottom]; }, i);
      const [w, h] = [got.box[2] - got.box[0], got.box[3] - got.box[1]];
      // the case needs the move: placed at the element it would cross the edge
      // and it moves in whole: a fixed box left at the element would shrink
      // to the room there (claunch-5cijd.20 TRIED), so its width is the one
      // a copy of it takes at the window's corner
      if (side === "right") {
        const natural = await page.$eval("#ap-tip", (tt) => {
          const c = tt.cloneNode(true); c.id = ""; Object.assign(c.style, { left: "0px", top: "0px", visibility: "hidden" });
          document.body.appendChild(c); const nw = c.getBoundingClientRect().width; c.remove(); return nw;
        });
        assert.ok(w >= natural - 0.5, `right: the tooltip keeps its width (${w}px of ${natural}px), not squeezed to the room by the edge`);
        assert.ok(el[0] + w > got.vw, `right: ${el[0]} + ${w} crosses ${got.vw}`);
        assert.ok(got.box[2] <= got.vw - 8 + 0.5, `right: the margin to the edge (${got.box[2]})`);
      }
      else assert.ok(el[1] + 6 + h > got.vh, `bottom: ${el[1]} + ${h} crosses ${got.vh}`);
      inside(got, `element at the ${side} edge`);
      await page.keyboard.press("Escape");
    }

    assert.deepEqual(errors, [], "no page errors");
    console.log("attntip: ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
