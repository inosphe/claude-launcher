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
        (spawn and exit), gap, group each show their renderer's fields, and
        no element of the picture carries an SVG <title>; a session the
        path did not pass through is a thin row whose name and fork take
        the session and spawn tooltips (claunch-5cijd.26);
     3. the session tooltip (d20-brief): the briefing digest in the session
        tab's order (one_line, goal, now, progress); with no briefing the
        opening task's first line and the issue id; a session the poll has
        not listed says so;
     4. trigger (d20-tip-trigger): hover shows after the delay, leaving hides;
        keyboard focus shows at once; a click or Enter pins (it stays while
        the pointer leaves), Escape and a press outside close it;
     5. bounds: every tooltip lies inside the window, also for elements at
        the window's right and bottom edges;
     6. the picture draws no jump mark: a move of five rows is a line
        (claunch-5cijd.26);
     7. links (claunch-5cijd.21): every session name, a node's event, a
        wait, the lines of a group and of a node of several events lead to
        the dashboard's page for it as a real <a href> (#/s/<name>,
        #/beads/<id>, #/wf/<scope>|<cwd>), the pane named in its title
        (thread th-…, QA q…, run) and, for a pane, in the address
        (?pane=&item=); the gap has none; the pointer can move from the
        element onto the tooltip without it closing (d21-reach);
        claunch-5cijd.29: off the canvas a plain click moves this tab to
        that address and opens no other, and a Ctrl+click or a middle
        click opens it in a new tab, which opens the session with that pane
        (the pane and item then leave the address); d21-dest kept: on the
        canvas a session's link opens its floating tile, a pane's link the
        tile and that pane's window, while an issue's or a run page's link
        moves the tab as anywhere else; a modified click is left to the
        browser; the standalone page's links move that page; the open
        waits list's lines lead where their waits' tooltips do. A wait mark takes the pointer over a box
        wider than its 1px dashed stroke (a hover at its centre fell in a
        dash gap when the row sat at some sub-pixel offsets). */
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
const TIP_HOLD = 400;   // longer than path.js's TIP_GRACE (150 ms)

let id = 0;
const ev = (at, kind, session, extra = {}) => ({ id: ++id, at, kind, session, pane: "", ref: `s:${session}`, refs: [],
  src: kind === "session.spawn" || kind === "session.exit" ? "daemon" : "dashboard", ...extra });
// six root rows visited in turn, then a move from the first to the last:
// five rows apart, drawn as a line (claunch-5cijd.26)
const ROOTS = ["r0", "r1", "r2", "r3", "r4", "r5"];
const EVENTS = [
  ev(NOW - 3000, "session.open", "s100"),
  ev(NOW - 2990, "session.spawn", "s100-a", { refs: ["parent:s100"] }),
  ev(NOW - 2900, "session.open", "s100-a"),
  ev(NOW - 2850, "terminal.input", "s100-a", { pane: "terminal" }),
  ev(NOW - 2800, "respond", "s100-a", { pane: "gate" }),
  ev(NOW - 2750, "session.open", "s200"),
  ev(NOW - 2700, "session.spawn", "s200-b", { refs: ["parent:s200"] }),
  // never visited: a thin row under s100, its fork clear of the path's line
  ev(NOW - 2690, "session.spawn", "s100-z", { refs: ["parent:s100"] }),
  ev(NOW - 2650, "session.open", "s200-b"),
  ev(NOW - 2600, "session.exit", "s200-b"),
  // a silence longer than IDLE_GAP (600 s): a gap
  ...ROOTS.map((s, k) => ev(NOW - 1200 + k * 30, "session.open", s)),
  ev(NOW - 950, "session.open", "r0"),
  ev(NOW - 900, "session.open", "r5"),
  ev(NOW - 120, "session.open", "s100"),
  // two answers in a row on s100: one node of two events, a QA and a thread
  ev(NOW - 100, "respond", "s100", { pane: "qa", ref: "qa:q1", src: "timeline" }),
  ev(NOW - 60, "respond", "s100", { pane: "thread", ref: "tmsg:th-abc:2", src: "timeline" }),
];
const EDGES = [
  { at: NOW - 2989, from: "session:s100", rel: "spawned", to: "session:s100-a", src: "code", conf: null },
  { at: NOW - 2699, from: "session:s200", rel: "spawned", to: "session:s200-b", src: "code", conf: null },
  { at: NOW - 2620, from: "session:s200-b", rel: "blocks", to: "session:s200", src: "model", conf: 0.7, quote: "s200-b가 s200을 막음" },
];
const iso = (t) => new Date(t * 1000).toISOString();
const TIMELINE = { sessions: {}, events: [], spans: [], decisions: [
  // two open waits a second apart on one row: one mark of two (group)
  { key: "gate:g1", session: "s100-a", source: "gate", title: "착지 승인", t: iso(NOW - 2840), t_close: null, state: "open",
    payload: { scope: "main", cwd: "/repo" } },
  { key: "tmsg:th-abc:1", session: "s100-a", source: "thread", title: "디자인 질문", t: iso(NOW - 2839), t_close: null, state: "open" },
  // one alone on another row (wait)
  { key: "qa:q9", session: "s200", source: "qa", title: "범위 확인", t: iso(NOW - 2740), t_close: iso(NOW - 1900), state: "closed",
    payload: { id: "q9" } },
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
    // the panes a new tab opens (?pane=&item=): one thread and one question each
    if (p === "/api/threads") {
      const s = url.searchParams.get("session");
      const threads = s === "s100-a" ? [{ id: "th-abc", session: "s100-a", title: "디자인 질문", status: "open", opened_by: "agent", last_seq: 1, updated_at: iso(NOW - 2839) }] : [];
      return json({ session: s, threads, guest_threads: [], open: threads.length });
    }
    if (p === "/api/threads/th-abc") return json({ thread: { id: "th-abc", session: "s100-a", title: "디자인 질문", status: "open", last_seq: 1, updated_at: iso(NOW - 2839) }, messages: [], has_older: false });
    if (p === "/api/qa") {
      const s = url.searchParams.get("session");
      const questions = s === "s100" ? [{ id: "q1", session: "s100", title: "설계 확인", status: "open", options: [], created_at: iso(NOW - 3000) }] : [];
      return json({ session: s, questions, unresolved: questions.length });
    }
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

/* CIEDE2000 colour difference of two rgb() strings (Sharma, Wu, Dalal 2005) */
function deltaE00(a, b) {
  const lab = (s) => {
    const [r, g, bl] = s.match(/[\d.]+/g).slice(0, 3).map(Number).map((v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    const f = (t) => (t > 216 / 24389 ? Math.cbrt(t) : (24389 / 27 * t + 16) / 116);
    const x = f((0.4124 * r + 0.3576 * g + 0.1805 * bl) / 0.95047), y = f(0.2126 * r + 0.7152 * g + 0.0722 * bl), z = f((0.0193 * r + 0.1192 * g + 0.9505 * bl) / 1.08883);
    return [116 * y - 16, 500 * (x - y), 200 * (y - z)];
  };
  const rad = Math.PI / 180;
  const [L1, a1, b1] = lab(a), [L2, a2, b2] = lab(b);
  const Cb = (Math.hypot(a1, b1) + Math.hypot(a2, b2)) / 2;
  const G = 0.5 * (1 - Math.sqrt(Cb ** 7 / (Cb ** 7 + 25 ** 7)));
  const p1 = (1 + G) * a1, p2 = (1 + G) * a2;
  const C1 = Math.hypot(p1, b1), C2 = Math.hypot(p2, b2);
  const h = (y, x) => (Math.atan2(y, x) / rad + 360) % 360;
  const h1 = h(b1, p1), h2 = h(b2, p2);
  let dh = h2 - h1;
  if (C1 * C2 === 0) dh = 0; else if (dh > 180) dh -= 360; else if (dh < -180) dh += 360;
  const dH = 2 * Math.sqrt(C1 * C2) * Math.sin(dh * rad / 2);
  const Lm = (L1 + L2) / 2, Cm = (C1 + C2) / 2;
  let hm = h1 + h2;
  if (C1 * C2 !== 0) hm = Math.abs(h1 - h2) > 180 ? (h1 + h2 < 360 ? (h1 + h2 + 360) / 2 : (h1 + h2 - 360) / 2) : (h1 + h2) / 2;
  const T = 1 - 0.17 * Math.cos((hm - 30) * rad) + 0.24 * Math.cos(2 * hm * rad) + 0.32 * Math.cos((3 * hm + 6) * rad) - 0.2 * Math.cos((4 * hm - 63) * rad);
  const Rc = 2 * Math.sqrt(Cm ** 7 / (Cm ** 7 + 25 ** 7));
  const Rt = -Math.sin(2 * 30 * Math.exp(-(((hm - 275) / 25) ** 2)) * rad) * Rc;
  const Sl = 1 + 0.015 * (Lm - 50) ** 2 / Math.sqrt(20 + (Lm - 50) ** 2), Sc = 1 + 0.045 * Cm, Sh = 1 + 0.015 * Cm * T;
  const dL = (L2 - L1) / Sl, dC = (C2 - C1) / Sc, dHs = dH / Sh;
  return Math.sqrt(dL * dL + dC * dC + dHs * dHs + Rt * dC * dHs);
}
/* the colour a stroke of opacity o shows over bg, as rgb() */
function over(fg, bg, o) {
  const [f, b] = [fg, bg].map((s) => s.match(/[\d.]+/g).slice(0, 3).map(Number));
  return `rgb(${f.map((v, i) => Math.round(o * v + (1 - o) * b[i])).join(", ")})`;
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

    // ---- 1b. one colour per use (claunch-5cijd.23 d23-scheme) -----------
    // Each use's colour, as the drawing paints it (a fixed stroke-opacity
    // composited over the background), reads at 3:1 against the panel's
    // background and its surface in both themes (WCAG 1.4.11, non-text
    // contrast), and any two line uses differ by CIEDE2000 ΔE ≥ 15. The
    // irreversible red is a filled ◆ and a label, never a line, so it is
    // held to the contrast only; a model reference's opacity is its
    // confidence (the legend says so), so its token is measured.
    const uses = () => page.evaluate(() => {
      const b = document.querySelector("#attn-panel .attn-panel-body");
      const svg = b.querySelector(".tree-svg");
      const NS = "http://www.w3.org/2000/svg";
      const probe = (tag, cls, prop) => {
        const e = document.createElementNS(NS, tag); e.setAttribute("class", cls); svg.appendChild(e);
        const cs = getComputedStyle(e);
        const r = { c: cs[prop], o: Number(prop === "stroke" ? cs.strokeOpacity : cs.fillOpacity) * Number(cs.opacity), dash: cs.strokeDasharray, w: cs.strokeWidth };
        e.remove(); return r;
      };
      const surface = getComputedStyle(b.querySelector(".tree-wrap .names") || b).backgroundColor;
      return { bg: getComputedStyle(b).backgroundColor, surface,
        line: { work: probe("line", "st st-work", "stroke"), wait: probe("line", "st st-wait", "stroke"), idle: probe("line", "st st-idle", "stroke"),
          attn: probe("path", "attn", "stroke"), ref: probe("path", "ref ref-code", "stroke"), spawn: probe("path", "fork", "stroke") },
        other: { irrev: probe("path", "nd nd-irrev", "fill"), refModel: probe("path", "ref ref-model", "stroke"),
          exit: probe("line", "exit", "stroke") },
        // the thread message marks (claunch-5cijd.32): the person ● filled,
        // an agent □ and a guest ◇ outlined
        msg: { user: probe("circle", "mk-msg mk-msg-user", "fill"), agent: probe("rect", "mk-msg mk-msg-agent", "stroke"),
          guest: probe("path", "mk-msg mk-msg-guest", "stroke") } };
    });
    const table = {};
    for (const th of ["light", "dark"]) {
      await page.evaluate((x) => claunchTheme.set(x), th);
      const u = await uses();
      const all = { ...u.line, irrev: u.other.irrev, msgUser: u.msg.user, msgAgent: u.msg.agent, msgGuest: u.msg.guest };
      const shown = Object.fromEntries(Object.entries(all).map(([k, v]) => [k, over(v.c, u.bg, v.o)]));
      for (const [k, v] of Object.entries(all)) {
        for (const [where, bgc] of [["bg", u.bg], ["surface", u.surface]]) {
          const c = over(v.c, bgc, v.o), cr = contrast(c, bgc);
          assert.ok(cr >= 3, `${th} ${k} ${c} on ${where} ${bgc}: contrast ${cr.toFixed(2)} < 3`);
        }
      }
      const keys = Object.keys(u.line);
      for (let i = 0; i < keys.length; i++) for (let j = i + 1; j < keys.length; j++) {
        const d = deltaE00(shown[keys[i]], shown[keys[j]]);
        assert.ok(d >= 15, `${th} ${keys[i]}–${keys[j]}: ΔE00 ${d.toFixed(1)} < 15`);
      }
      // the three writers of a thread message read apart, and the guest's
      // apart from the wait marks it sits beside (claunch-5cijd.32)
      for (const [p, q] of [["msgUser", "msgAgent"], ["msgUser", "msgGuest"], ["msgAgent", "msgGuest"], ["msgGuest", "wait"]]) {
        const d = deltaE00(shown[p], shown[q]);
        assert.ok(d >= 15, `${th} ${p}–${q}: ΔE00 ${d.toFixed(1)} < 15`);
      }
      // the families: a reference of either source is the one green, the
      // end of a session the work line's colour, thicker
      assert.equal(u.other.refModel.c, u.line.ref.c, `${th}: both references are green`);
      assert.equal(u.other.exit.c, u.line.work.c, `${th}: the session end is the work line's colour`);
      assert.ok(parseFloat(u.other.exit.w) >= 2 * parseFloat(u.line.work.w), `${th}: the session end is a thick bar (${u.other.exit.w})`);
      table[th] = shown;
    }
    if (process.env.ATTNTIP_COLORS) console.log(JSON.stringify(table));
    await page.evaluate(() => claunchTheme.set("light"));

    // ---- 2./3. one tooltip per kind ------------------------------------
    assert.equal(await page.$$eval("#attn-panel svg title", (ts) => ts.length), 0, "no element keeps an SVG <title>");
    const kinds = await page.$$eval("#attn-panel [data-tip-kind]", (es) => [...new Set(es.map((e) => e.dataset.tipKind))].sort());
    assert.deepEqual(kinds, ["gap", "group", "life", "node", "ref", "session", "wait"], "the seven kinds are drawn");
    // A poll redraw can replace the element under the pointer right after the tooltip
    // opened; the tooltip then goes with it (the redraw rule above). Hover again, up to three times.
    const tipOf = async (sel) => {
      for (let n = 1; ; n++) {
        await page.mouse.move(1, 1);
        await page.waitForFunction(() => !document.querySelector("#ap-tip"));
        const el = await page.$(sel);
        assert.ok(el, `no element ${sel}`);
        await el.scrollIntoViewIfNeeded();
        await el.hover({ force: true });
        await page.waitForSelector("#ap-tip", { timeout: HARNESS_TIMEOUT });
        const t = await page.$eval("#ap-tip", (t) => {
          const r = t.getBoundingClientRect();
          return { kind: t.dataset.kind, text: t.textContent, pinned: t.classList.contains("pinned"), box: [r.left, r.top, r.right, r.bottom], vw: innerWidth, vh: innerHeight };
        }).catch((e) => { if (n >= 3) throw e; return null; });
        if (t) return t;
      }
    };
    const inside = (t, what) => {
      const [l, tp, r, b] = t.box;
      assert.ok(l >= 0 && tp >= 0 && r <= t.vw && b <= t.vh, `${what}: tooltip ${t.box.map(Math.round)} inside ${t.vw}x${t.vh}`);
    };
    const S = (name) => `#attn-panel svg.names text.lane-name[data-session="${name}"]`;
    // the node of two events on s100 (a QA answer and a thread message)
    const SN = () => '#attn-panel g.node[data-n="2"][data-session="s100"]';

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
    t = await tipOf('#attn-panel g.branch[data-session="s200-b"] path.fork[data-tip-kind="life"]');
    assert.match(t.text, /^spawns200 → s200-b/);
    t = await tipOf('#attn-panel line.exit[data-tip-kind="life"]');
    assert.match(t.text, /^세션 종료s200-b시각\d\d:\d\d/);
    t = await tipOf('#attn-panel g.branch.thin[data-session="s100-z"] path.fork[data-tip-kind="life"]');
    assert.match(t.text, /^spawns100 → s100-z시각\d\d:\d\d/);
    t = await tipOf('#attn-panel g.gap[data-tip-kind="gap"]');
    assert.match(t.text, /^공백(\d+시간 )?\d+분구간\d\d:\d\d–\d\d:\d\d/);
    t = await tipOf('#attn-panel svg.names text.lane-name.thin[data-session="s100-z"]');
    assert.match(t.text, /s100-z/); assert.match(t.text, /접힌 세션의 한 줄/);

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
    assert.equal(await page.$$eval("#attn-panel g.jump, #attn-panel g.jump-dense", (e) => e.length), 0, "no jump marks");

    // ---- 7. links (claunch-5cijd.21) -----------------------------------
    await page.evaluate(([vw, vh]) => { Object.assign(AttnPanel.state, { x: 8, y: 8, w: vw - 400, h: vh - 120 }); AttnPanel.setMax(true); }, [VW, VH]);
    await page.waitForTimeout(300);
    await drawn();
    // the links of the tooltip an element shows: [text, hash of the href, title]
    const linksOf = async (sel) => {
      await tipOf(sel);
      return page.$$eval("#ap-tip a.tip-link", (as) => as.map((a) => [a.textContent, new URL(a.href).hash, a.title, a.target]));
    };
    const has = (links, text, hash, hint, what) => {
      const hit = links.find(([x, h]) => x === text && h === hash);
      assert.ok(hit, `${what}: a link "${text}" to ${hash} in ${JSON.stringify(links)}`);
      if (hint) assert.match(hit[2], hint, `${what}: ${text}'s title`);
    };
    let L = await linksOf(S("s100"));
    has(L, "s100", "#/s/s100", /^세션 s100$/, "session s100");
    has(L, "claunch-x1", "#/beads/claunch-x1", /^이슈 claunch-x1$/, "session s100's issue");
    L = await linksOf(S("s100-a"));
    has(L, "s100", "#/s/s100", null, "s100-a's parent");
    has(L, "claunch-x2", "#/beads/claunch-x2", null, "s100-a's issue");
    // a node of one event: its label leads to the pane the event names
    L = await linksOf('#attn-panel g.node[data-shape="irreversible"]');
    assert.equal(L[0][1], "#/s/s100-a?pane=run", "the gate answer's label");
    assert.match(L[0][2], /^세션 s100-a · run$/, "a gate answer opens the run pane");
    has(L, "s100-a", "#/s/s100-a", null, "the node's session");
    // a node of two events: a link per line, each to its own item
    L = await linksOf('#attn-panel g.node[data-n="2"][data-session="s100"]');
    assert.ok(L.some(([, h, hint]) => h === "#/s/s100?pane=qa&item=q1" && hint === "세션 s100 · QA q1"), `the QA line: ${JSON.stringify(L)}`);
    assert.ok(L.some(([, h, hint]) => h === "#/s/s100?pane=threads&item=th-abc" && hint === "세션 s100 · thread th-abc"), `the thread line: ${JSON.stringify(L)}`);
    // waits: a QA one alone, a gate one (its directory known: the run page) and a thread one in a group
    L = await linksOf('#attn-panel g.mark[data-tip-kind="wait"]');
    has(L, "QA", "#/s/s200?pane=qa&item=q9", /^세션 s200 · QA q9$/, "the QA wait");
    has(L, "s200", "#/s/s200", null, "the wait's session");
    L = await linksOf('#attn-panel g.mark[data-tip-kind="group"]');
    has(L, "게이트", `#/wf/${encodeURIComponent("main|/repo")}`, /^run 페이지 main$/, "the gate wait in the group");
    has(L, "thread", "#/s/s100-a?pane=threads&item=th-abc", /^세션 s100-a · thread th-abc$/, "the thread wait in the group");
    // sessions in a reference, a thin row's spawn, an exit and a thin row's name
    L = await linksOf('#attn-panel g.mark[data-tip-kind="ref"]');
    has(L, "s200-b", "#/s/s200-b", null, "ref from"); has(L, "s200", "#/s/s200", null, "ref to");
    L = await linksOf('#attn-panel g.branch.thin[data-session="s100-z"] path.fork[data-tip-kind="life"]');
    has(L, "s100", "#/s/s100", null, "spawn parent"); has(L, "s100-z", "#/s/s100-z", null, "spawn child");
    L = await linksOf('#attn-panel line.exit[data-tip-kind="life"]');
    has(L, "s200-b", "#/s/s200-b", null, "the exited session");
    L = await linksOf('#attn-panel svg.names text.lane-name.thin[data-session="s100-z"]');
    has(L, "s100-z", "#/s/s100-z", null, "a thin row's session");
    assert.deepEqual(await linksOf('#attn-panel g.gap[data-tip-kind="gap"]'), [], "a gap leads nowhere");
    assert.ok(L.every(([, , , target]) => target === "_top"), "a plain click moves the window the page is in (claunch-5cijd.29)");

    // a mark takes the pointer around its 1px stroke: at its centre and a
    // few pixels off, the point is its hit box, its stroke, or an element
    // with a tooltip of its own drawn above it -- never the bare picture
    const missed = await page.evaluate(() => [...document.querySelectorAll("#attn-panel g.mark[data-tip]")].flatMap((g) => {
      const r = g.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + 4;
      return [[0, 0], [-1, -1], [1, 1], [0, -2], [0, 2], [-3, 0], [3, 6]].filter(([dx, dy]) => {
        const h = document.elementFromPoint(cx + dx, cy + dy);
        return !(h && h.closest && (h.closest("[data-tip]") || h.closest(`[data-tip-for="${g.dataset.tip}"]`)));
      }).map(([dx, dy]) => `${g.dataset.tipKind}@${dx},${dy}`);
    }));
    assert.deepEqual(missed, [], "a mark's centre and its neighbourhood take the pointer");
    // and a hover there shows the mark's tooltip where nothing covers it
    const waitAt = await page.$eval('#attn-panel g.mark[data-tip-kind="wait"]', (g) => { const r = g.getBoundingClientRect(); return [r.left + r.width / 2 + 2, r.top + 1]; });
    await page.mouse.move(1, 1);
    await page.waitForFunction(() => !document.querySelector("#ap-tip"));
    await page.mouse.move(waitAt[0], waitAt[1]);
    await page.waitForSelector("#ap-tip", { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.$eval("#ap-tip", (t) => t.dataset.kind), "wait", "2px off the dashed stroke the wait's tooltip shows");
    await page.waitForTimeout(TIP_HOLD);
    assert.ok(await page.$("#ap-tip"), "and stays while the pointer rests on the hit box");

    // the open waits list on the right: each line leads where its wait's tooltip does
    const waitsList = await page.$$eval("#attn-panel #ap-waits-list li[data-session]", (lis) => lis.map((li) =>
      [...li.querySelectorAll("a.tip-link")].map((a) => [a.textContent, new URL(a.href).hash, a.title])));
    assert.equal(waitsList.length, 2, `two open waits listed: ${JSON.stringify(waitsList)}`);
    const flat = waitsList.flat();
    has(flat, "게이트", `#/wf/${encodeURIComponent("main|/repo")}`, /^run 페이지 main$/, "the list's gate wait");
    has(flat, "착지 승인", `#/wf/${encodeURIComponent("main|/repo")}`, null, "the list's gate wait title");
    has(flat, "thread", "#/s/s100-a?pane=threads&item=th-abc", /^세션 s100-a · thread th-abc$/, "the list's thread wait");
    has(flat, "디자인 질문", "#/s/s100-a?pane=threads&item=th-abc", /thread th-abc$/, "the list's thread wait title");
    assert.equal(flat.filter(([x, h]) => x === "s100-a" && h === "#/s/s100-a").length, 2, "each line's session leads to its page");

    // the links read against the tooltip in both themes (AA, 12px text)
    for (const th of ["dark", "light"]) {
      await page.evaluate((x) => claunchTheme.set(x), th);
      await tipOf(S("s100"));
      const [fg, bg] = await page.$eval("#ap-tip a.tip-link", (a) => [getComputedStyle(a).color, getComputedStyle(document.querySelector("#ap-tip")).backgroundColor]);
      assert.ok(contrast(fg, bg) >= 4.5, `${th} link contrast ${contrast(fg, bg).toFixed(2)} (${fg} on ${bg})`);
    }

    // d21-reach: from the element onto the tooltip, it stays; off the tooltip, it closes
    await tipOf(S("s100"));
    const box = await page.$eval("#ap-tip", (tt) => { const r = tt.getBoundingClientRect(); return [r.left + 12, r.top + 8]; });
    await page.mouse.move(box[0], box[1], { steps: 4 });
    await page.waitForTimeout(400);
    assert.equal(await page.$eval("#ap-tip", (tt) => tt.classList.contains("pinned")), false, "still unpinned");
    // a poll redraws the picture every pollMs: the tooltip under the pointer stays
    await page.evaluate(() => AttnPanel.controller().redraw());
    assert.ok(await page.$("#ap-tip"), "a redraw keeps the tooltip the pointer is in");
    await page.mouse.move(1, 1);
    await page.waitForFunction(() => !document.querySelector("#ap-tip"), null, { timeout: HARNESS_TIMEOUT });
    // a redraw while the pointer is still on the element: the pointer
    // reaching the tooltip within the grace keeps it (the 1-in-10 race)
    await tipOf(S("s100"));
    const box2 = await page.$eval("#ap-tip", (tt) => { const r = tt.getBoundingClientRect(); return [r.left + 12, r.top + 8]; });
    await page.evaluate(() => AttnPanel.controller().redraw());
    await page.mouse.move(box2[0], box2[1]);
    await page.waitForTimeout(400);
    assert.ok(await page.$("#ap-tip"), "a redraw before the pointer reaches the tooltip keeps it");
    await page.mouse.move(1, 1);
    await page.waitForFunction(() => !document.querySelector("#ap-tip"), null, { timeout: HARNESS_TIMEOUT });
    // claunch-5cijd.24: the panel redraws on every ledger frame. A redraw
    // while the pointer rests on the element keeps its tooltip, now on the
    // new copy of the element, and still saying the same thing
    const before = await tipOf(S("s100"));
    for (let i = 0; i < 3; i++) {
      await page.evaluate(() => AttnPanel.controller().redraw());
      await page.waitForTimeout(TIP_HOLD);
    }
    const kept = await page.evaluate(() => {
      const tt = document.getElementById("ap-tip");
      if (!tt) return null;
      const on = document.querySelector('[aria-describedby="ap-tip"]');
      return { text: tt.textContent, bound: !!on && on.isConnected };
    });
    assert.ok(kept, "a redraw keeps the tooltip of the element the pointer rests on");
    assert.equal(kept.text, before.text, "and it says what it said");
    assert.ok(kept.bound, "and it belongs to the redrawn element");
    // from there the pointer still reaches the tooltip
    const box3 = await page.$eval("#ap-tip", (tt) => { const r = tt.getBoundingClientRect(); return [r.left + 12, r.top + 8]; });
    await page.mouse.move(box3[0], box3[1], { steps: 4 });
    await page.waitForTimeout(400);
    assert.ok(await page.$("#ap-tip"), "after a redraw the pointer still reaches the tooltip");
    // a redraw when the pointer left the element for elsewhere: it closes
    await page.mouse.move(1, 1);
    await page.evaluate(() => AttnPanel.controller().redraw());
    await page.waitForFunction(() => !document.getElementById("ap-tip"), null, { timeout: HARNESS_TIMEOUT })
      .catch(() => assert.fail("a redraw does not keep a tooltip the pointer left"));
    // a redraw inside the hover delay: the pointer on the new element still
    // gets the tooltip it waited for
    {
      const el = await page.$(S("s100"));
      await el.scrollIntoViewIfNeeded();
      await el.hover({ force: true });
      await page.evaluate(() => AttnPanel.controller().redraw());
      await page.waitForSelector("#ap-tip", { timeout: HARNESS_TIMEOUT })
        .catch(() => assert.fail("a redraw in the hover delay drops the tooltip the pointer waited for"));
    }
    // claunch-5cijd.25: a redraw puts the tree back where it was scrolled.
    // The new tree starts at 0, so putting it back fires a scroll, and that
    // scroll closed the tooltip the pointer was in on its way to a link.
    // Scrolled to the right end (the first draw's place) and to the middle.
    for (const where of ["end", "middle"]) {
      const sc = await page.evaluate((w) => {
        const s = document.getElementById("ap-tree-scroll");
        s.scrollLeft = w === "end" ? s.scrollWidth : Math.floor((s.scrollWidth - s.clientWidth) / 2);
        return [s.scrollLeft, s.scrollWidth, s.clientWidth];
      }, where);
      assert.ok(sc[0] > 0, `${where}: the tree scrolls sideways (${sc})`);
      await tipOf(S("s100"));
      const into = await page.$eval("#ap-tip", (tt) => { const r = tt.getBoundingClientRect(); return [r.left + 12, r.top + 8]; });
      await page.mouse.move(into[0], into[1], { steps: 4 });
      await page.evaluate(() => AttnPanel.controller().redraw());
      await page.waitForTimeout(TIP_HOLD);
      assert.ok(await page.$("#ap-tip"), `${where}: a redraw that puts the scrolled tree back keeps the tooltip the pointer is in`);
      assert.equal(await page.$eval("#ap-tree-scroll", (s) => s.scrollLeft), sc[0], `${where}: and the tree is where it was`);
    }
    // a scroll the person makes still closes it
    await page.$eval("#ap-tree-scroll", (s) => { s.scrollLeft = 0; });
    await page.waitForFunction(() => !document.getElementById("ap-tip"), null, { timeout: HARNESS_TIMEOUT })
      .catch(() => assert.fail("a scroll of the tree closes an unpinned tooltip"));

    // the click: a modified one is left to the browser
    await page.evaluate(() => {
      window.__clicks = [];
      window.addEventListener("click", (e) => { if (window.__clicks && e.target.closest && e.target.closest("a.tip-link")) { window.__clicks.push(e.defaultPrevented); e.preventDefault(); } });
    });
    await tipOf(S("s100"));
    const link = await page.$('#ap-tip a.tip-link[href$="#/s/s100"]');
    await link.click({ modifiers: ["Control"] });
    assert.ok(await page.$("#ap-tip"), "a modified click leaves the tooltip open");
    const pick = await page.evaluate(() => window.__clicks);
    assert.deepEqual(pick, [false], "a modified click is not taken from the browser");
    await page.evaluate(() => { window.__clicks = null; });   // let the next ones through
    await page.evaluate(() => { location.hash = "#/"; });

    // claunch-5cijd.29 off the canvas: a plain click moves this tab to the link's address, no new tab;
    // a Ctrl+click (and a middle click) opens a new tab there. A new tab records the item its panes are asked to show (QaPane.reveal, ThreadsPane.focus).
    await ctx.addInitScript(() => {
      for (const [g, fn] of [["QaPane", "reveal"], ["ThreadsPane", "focus"]]) {
        let v;
        Object.defineProperty(globalThis, g, { configurable: true, get: () => v, set(x) {
          if (x && typeof x[fn] === "function") {
            const f = x[fn];
            x[fn] = function (...a) { (globalThis.__asked = globalThis.__asked || []).push([g, ...a]); return f.apply(this, a); };
          }
          v = x;
        } });
      }
    });
    const newTab = async (click) => {
      const [tab] = await Promise.all([ctx.waitForEvent("page", { timeout: HARNESS_TIMEOUT }), click()]);
      tab.on("pageerror", () => {});   // the new tab's own fixture reads are not this check
      return tab;
    };
    const sameTab = async (click, hash, what) => {
      const pages0 = ctx.pages().length;
      await click();
      await page.waitForFunction((h) => location.hash === h, hash, { timeout: HARNESS_TIMEOUT })
        .catch(async () => assert.fail(`${what}: this tab moves to ${hash}, at ${await page.evaluate(() => location.hash)}`));
      await page.waitForTimeout(200);
      assert.equal(ctx.pages().length, pages0, `${what}: no new tab`);
    };
    await tipOf(S("s100"));
    await sameTab(() => page.click('#ap-tip a.tip-link[href$="#/s/s100"]'), "#/s/s100", "a session's link");
    await page.evaluate(() => { location.hash = "#/"; });
    await drawn();
    // the same session link with Ctrl and with the middle button: a new tab, this one stays
    await tipOf(S("s100"));
    let tab = await newTab(() => page.click('#ap-tip a.tip-link[href$="#/s/s100"]', { modifiers: ["Control"] }));
    assert.equal(tab.url(), `${base}#/s/s100`, "a Ctrl+click opens the session's page in a new tab");
    assert.equal(await page.evaluate(() => location.hash), "#/", "a Ctrl+click leaves this tab where it was");
    await tab.close();
    await tipOf(S("s100"));
    tab = await newTab(() => page.click('#ap-tip a.tip-link[href$="#/s/s100"]', { button: "middle" }));
    assert.equal(tab.url(), `${base}#/s/s100`, "a middle click opens the session's page in a new tab");
    assert.equal(await page.evaluate(() => location.hash), "#/", "a middle click leaves this tab where it was");
    await tab.close();
    // a node's QA event, plain: this tab opens the session with its QA pane, and the address loses ?pane=&item=
    await tipOf(SN());
    await page.click('#ap-tip a.tip-link[title="세션 s100 · QA q1"]');
    await page.waitForFunction(() => location.hash === "#/s/s100", null, { timeout: HARNESS_TIMEOUT })
      .catch(async () => assert.fail(`the QA event's plain click: this tab at ${await page.evaluate(() => location.hash)}`));
    const layP = await page.evaluate(() => { const l = sessLayoutFor("s100"); return [l.split, l.pane]; });
    assert.ok(layP[0] && (layP[1] === "qa" || layP[1] === "both"), `a plain click opens s100 with its QA pane in this tab: ${JSON.stringify(layP)}`);
    await page.evaluate(() => { location.hash = "#/"; });
    await drawn();
    // the same with Ctrl: the new tab opens the session with its QA pane
    await tipOf(SN());
    tab = await newTab(() => page.click('#ap-tip a.tip-link[title="세션 s100 · QA q1"]', { modifiers: ["Control"] }));
    assert.equal(tab.url(), `${base}#/s/s100?pane=qa&item=q1`, "the QA event's new tab address");
    await tab.waitForFunction(() => location.hash === "#/s/s100", null, { timeout: HARNESS_TIMEOUT });
    assert.doesNotMatch(tab.url(), /[?&](pane|item)=/, "the new tab's address loses ?pane=&item= once the pane is open");
    const lay = await tab.evaluate(() => { const l = sessLayoutFor("s100"); return [l.split, l.pane]; });
    assert.ok(lay[0] && (lay[1] === "qa" || lay[1] === "both"), `the new tab opens s100 with its QA pane: ${JSON.stringify(lay)}`);
    assert.deepEqual(await tab.evaluate(() => globalThis.__asked || []), [["QaPane", "s100", "q1"]], "the new tab's QA pane is asked for q1");
    await tab.close();
    // a line of the open waits list: the thread wait, plain in this tab, Ctrl in a new tab with the threads pane
    await sameTab(() => page.click('#attn-panel #ap-waits-list a.tip-link[title="세션 s100-a · thread th-abc"]'), "#/s/s100-a", "the list's thread wait");
    await page.evaluate(() => { location.hash = "#/"; });
    await drawn();
    tab = await newTab(() => page.click('#attn-panel #ap-waits-list a.tip-link[title="세션 s100-a · thread th-abc"]', { modifiers: ["Control"] }));
    assert.equal(tab.url(), `${base}#/s/s100-a?pane=threads&item=th-abc`, "the list's thread wait opens a new tab");
    await tab.waitForFunction(() => location.hash === "#/s/s100-a", null, { timeout: HARNESS_TIMEOUT });
    const layT = await tab.evaluate(() => { const l = sessLayoutFor("s100-a"); return [l.split, l.pane]; });
    assert.ok(layT[0] && (layT[1] === "threads" || layT[1] === "both"), `the new tab opens s100-a with its threads pane: ${JSON.stringify(layT)}`);
    assert.deepEqual(await tab.evaluate(() => globalThis.__asked || []), [["ThreadsPane", "s100-a", "th-abc", ""]], "the new tab's threads pane is asked for th-abc");
    await tab.close();
    // an item the session does not have: the pane says so and puts no other item in its place
    // (s7341 th-3686b3 m-8282dc85); picking one from the list takes the note away
    tab = await ctx.newPage();
    tab.on("pageerror", (e) => errors.push(`[th-nope] ${e}`));
    await tab.goto(`${base}#/s/s100-a?pane=threads&item=th-nope`);
    await tab.waitForSelector('.th-item[data-id="th-abc"]', { timeout: HARNESS_TIMEOUT });
    await tab.waitForSelector(".th-missing", { timeout: HARNESS_TIMEOUT });
    assert.match(await tab.$eval(".th-missing", (e) => e.textContent), /th-nope/, "the threads pane names the thread it could not find");
    assert.equal(await tab.$(".th-item.on"), null, "and selects no other thread in its place");
    // (the attention panel, open and maximized in this context, covers the pane: the click goes to the row itself)
    await tab.$eval('.th-item[data-id="th-abc"]', (li) => li.click());
    await tab.waitForSelector('.th-item.on[data-id="th-abc"]', { timeout: HARNESS_TIMEOUT });
    assert.equal(await tab.$(".th-missing"), null, "the reader's own pick takes the note away");
    await tab.close();
    tab = await ctx.newPage();
    tab.on("pageerror", (e) => errors.push(`[q-nope] ${e}`));
    await tab.goto(`${base}#/s/s100?pane=qa&item=q-nope`);
    await tab.waitForSelector(".qa-missing", { timeout: HARNESS_TIMEOUT });
    assert.match(await tab.$eval(".qa-missing", (e) => e.textContent), /q-nope/, "the QA pane names the question it could not find");
    await tab.close();
    // a pane this page does not know opens nothing, and the address still loses it
    // (the QA path rewrites the address on its own when it opens the session; this one has only takePaneFromAddress)
    tab = await ctx.newPage();
    tab.on("pageerror", (e) => errors.push(`[pane-nope] ${e}`));
    await tab.goto(`${base}#/s/s100?pane=nope&item=x&keep=1`);
    await tab.waitForFunction(() => typeof booted !== "undefined" && booted === true, null, { timeout: HARNESS_TIMEOUT });
    await tab.waitForFunction(() => !/[?&](pane|item)=/.test(location.hash), null, { timeout: HARNESS_TIMEOUT })
      .catch(async () => assert.fail(`an unknown pane leaves the address: ${await tab.evaluate(() => location.hash)}`));
    assert.equal(await tab.evaluate(() => location.hash), "#/s/s100?keep=1", "the address keeps the other query parameters");
    assert.deepEqual(await tab.evaluate(() => globalThis.__asked || []), [], "an unknown pane asks no pane for an item");
    await tab.close();

    // d21-dest on the canvas: a session opens as a floating tile there, no new tab
    await page.evaluate(() => { location.hash = "#/canvas"; });
    await page.waitForFunction(() => globalThis.CanvasPage && CanvasPage.covers(), null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => { if (AttnPanel.element().hidden) AttnPanel.open(); });
    await drawn();
    const tabs0 = ctx.pages().length;
    // a modified click on the canvas is the browser's too: no tile (d21-dest 3).
    // (the recording listener from the check above is still on the window; this turns it back on)
    await page.evaluate(() => { window.__clicks = []; });
    await tipOf(S("s100"));
    await page.click('#ap-tip a.tip-link[href$="#/s/s100"]', { modifiers: ["Control"] });
    await page.waitForTimeout(300);
    assert.deepEqual(await page.evaluate(() => window.__clicks), [false], "a modified click on the canvas is not taken from the browser");
    assert.equal(await page.$('.canvas-tile[data-session="s100"]'), null, "a modified click on the canvas opens no tile");
    await page.evaluate(() => { window.__clicks = null; });
    await tipOf(S("s100"));
    await page.click('#ap-tip a.tip-link[href$="#/s/s100"]');
    await page.waitForSelector('.canvas-tile[data-session="s100"]', { timeout: HARNESS_TIMEOUT });
    assert.equal(await page.evaluate(() => location.hash), "#/canvas", "the canvas stays on screen");
    // a pane's link: s100-a's tile, and its threads window when the canvas can draw it
    await tipOf(SN());
    await page.click('#ap-tip a.tip-link[title="세션 s100 · thread th-abc"]');
    await page.waitForTimeout(300);
    assert.equal(await page.$$eval('.canvas-tile[data-session="s100"]', (t) => t.length), 1, "the pane's link raises the same tile, no second one");
    const canvasPane = await page.evaluate(() => CanvasPage.panelShows("s100", "threads"));
    assert.equal(canvasPane, true, "a pane's link on the canvas opens that pane's window beside the tile");
    assert.equal(ctx.pages().length, tabs0, "no new tab for a session on the canvas");
    // an issue is not a session: Ctrl+click is a new tab, on the canvas too
    await tipOf(S("s100"));
    tab = await newTab(() => page.click('#ap-tip a.tip-link[href$="#/beads/claunch-x1"]', { modifiers: ["Control"] }));
    assert.equal(tab.url(), `${base}#/beads/claunch-x1`, "an issue's Ctrl+click opens a new tab on the canvas");
    await tab.close();
    // a run page is not a session: a gate wait's plain click moves this tab off the canvas, no tile
    const wfHref = `#/wf/${encodeURIComponent("main|/repo")}`;
    await sameTab(() => page.click(`#attn-panel #ap-waits-list a.tip-link[href$="${wfHref}"]`), wfHref, "a gate wait's run page on the canvas");
    assert.equal(await page.$('.canvas-tile[data-session="s100-a"]'), null, "the gate wait's link opens no tile for its session");
    await page.evaluate(() => { location.hash = "#/"; });
    await page.waitForFunction(() => !CanvasPage.covers(), null, { timeout: HARNESS_TIMEOUT });

    // the standalone page: a plain click moves that page into the dashboard
    const solo = await ctx.newPage();
    solo.on("pageerror", (e) => errors.push(String(e)));
    await solo.goto(`${base}static/ctxsum/index.html`);
    await solo.waitForSelector("#ap-chart .node", { timeout: HARNESS_TIMEOUT });
    const name = await solo.$('svg.names text.lane-name[data-session="s100"]');
    await name.hover({ force: true });
    await solo.waitForSelector("#ap-tip a.tip-link", { timeout: HARNESS_TIMEOUT });
    const soloLink = await solo.$eval('#ap-tip a.tip-link', (a) => [a.href, a.target, a.rel]);
    assert.deepEqual(soloLink, [`${base}#/s/s100`, "_top", ""], "the standalone page links to the dashboard's page in its own window");
    const soloPages = ctx.pages().length;
    solo.removeAllListeners("pageerror");
    solo.on("pageerror", () => {});   // the dashboard it moves to reads its own fixture: not this check
    await solo.click('#ap-tip a.tip-link');
    await solo.waitForURL(`${base}#/s/s100`, { timeout: HARNESS_TIMEOUT });
    assert.equal(ctx.pages().length, soloPages, "the standalone page's plain click opens no new tab");
    await solo.close();

    // ---- 5. bounds at the window's edges --------------------------------
    // the panel unmaximized in the bottom-right corner: the elements shown nearest the right and the bottom edge
    // get a tooltip that has no room on that side
    await page.evaluate(([vw, vh]) => { Object.assign(AttnPanel.state, { x: vw - 568, y: vh - 328, w: 560, h: 320 }); AttnPanel.setMax(false); }, [VW, VH]);
    await page.waitForTimeout(300);
    await drawn();
    const rect = await page.$eval("#attn-panel", (e) => { const r = e.getBoundingClientRect(); return [r.right, r.bottom]; });
    assert.ok(rect[0] <= VW && rect[1] <= VH && rect[0] > VW - 40 && rect[1] > VH - 40, `the panel sits at the corner: ${rect}`);
    // scrolled so the lowest element with a tooltip sits at the window's
    // bottom edge: the waits list has no scroll of its own (claunch-5cijd.31)
    // and in this narrow panel runs on under the picture, so the body's own
    // bottom is the list's links
    await page.evaluate(() => {
      const b = document.querySelector("#attn-panel .attn-panel-body");
      const top = b.getBoundingClientRect().top - b.scrollTop;
      const low = Math.max(...[...document.querySelectorAll("#attn-panel [data-tip]")].map((e) => e.getBoundingClientRect())
        .filter((r) => r.width > 0).map((r) => r.bottom - top));
      b.scrollTop = Math.max(0, Math.ceil(low - b.clientHeight + 1));
    });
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
