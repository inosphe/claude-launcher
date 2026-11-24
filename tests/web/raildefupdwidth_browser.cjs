/* The rail's definition-update mark, measured as a painted box.

   `raildefupdate_check.js` pins the LAYOUT CONTRACT (flex: none, a font and
   padding budget) out of the stylesheet text. That is not a measurement: a
   contract can hold while the mark is clipped, invisible, or wider than the
   rail it sits in. This harness opens the real dashboard under playwright,
   feeds `/api/cflow2/rail` two rows whose runs carry a definition-update
   verdict, and reads geometry off the drawn element.

   What has to hold, at both rail widths and in both themes:

   - `differs` (ready) and `mismatch` (blocked) each paint a mark with a real
     box — width and height above zero, and inside the row it belongs to;
   - the two verdicts are painted in different colours, and those colours are
     the header chip's own two (`.term-btn.defupdate-chip`), so one glyph
     means one thing on both surfaces;
   - a row with no verdict paints nothing (an icon on every row is noise);
   - and the row line containing the mark does not clip: `clientWidth` must
     cover `scrollWidth` with the mark present.

   A previous round claimed playwright was absent and shipped only the
   contract check. It is present; CLAUDE.md's browser-harness section names
   the NODE_PATH (claunch-oxbjf (1)). `STATIC_ROOT` lets a scratch stylesheet
   mutation be measured against the same assertions. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const { safeListen } = require("./safe_listen.cjs");

const root = process.env.STATIC_ROOT || path.join(__dirname, "../../src/claude_launcher/web/static");

const sessions = ["ready", "blocked", "quiet"].map((name) => ({
  name, status: "running", role: "worker", profile: "opencode", harness: "claude",
  cwd: "/repo",
}));

/* What `/api/cflow2/rail` answers. One row per live run; `definition_update`
   is the verdict `runtime.definition_check` measured at daemon start. */
const railRows = {
  ready: {
    cwd: "/repo", scope: "ready", workflow: "improv-worker-v2", status: "running",
    round: 2, current: ["작업 실행"], owed: [], gated: false,
    definition_update: { state: "differs", workflow: "improv-worker-v2" },
  },
  blocked: {
    cwd: "/repo", scope: "blocked", workflow: "improv-worker-v2", status: "running",
    round: 2, current: ["작업 실행"], owed: [], gated: false,
    definition_update: {
      state: "mismatch", workflow: "improv-worker-v2",
      problems: [{ instance: "work@3", node: "work", label: "work",
                   why: "no node with this id in the new definition" }],
    },
  },
  /* No verdict: the ordinary case, and the one that must stay empty. */
  quiet: {
    cwd: "/repo", scope: "quiet", workflow: "improv-worker-v2", status: "running",
    round: 2, current: ["작업 실행"], owed: [], gated: false,
  },
};

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname === "/boot.html") {
    res.setHeader("Content-Type", "text/html");
    return res.end(`<!doctype html><script>
      localStorage.setItem("claunch_token:/", "fixture-token");
      location.replace("/");
    </script>`);
  }
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/batch") { res.statusCode = 404; return res.end("{}"); }
    let data = {};
    if (url.pathname === "/api/daemon") data = { version: "fixture", boot_id: "defupd" };
    else if (url.pathname === "/api/sessions") data = { sessions, llm_configured: true };
    else if (url.pathname === "/api/cflow2/rail") data = { rows: railRows, now: 0 };
    else if (url.pathname.endsWith("/capture")) data = { lines: [] };
    else if (/^\/api\/(profiles|workspaces|mesh|cflow|harnesses|roles)$/.test(url.pathname)) data = [];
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

/* The header chip's two colours, measured through the browser rather than
   read out of the stylesheet text: the light theme is DERIVED (theme.js
   rewrites every colour in the sheets), so the hex in style.css is the dark
   value only. The chip is not on every page, so this probes it with the
   class alone and lets the live pipeline compute it. */
async function chipColours(page) {
  return page.evaluate(() => {
    const mk = (extra) => {
      const el = document.createElement("button");
      el.className = `term-btn defupdate-chip${extra ? ` ${extra}` : ""}`;
      el.textContent = "⇧";
      document.body.appendChild(el);
      const c = getComputedStyle(el).color;
      el.remove();
      return c;
    };
    return { ready: mk(""), blocked: mk("defupdate-blocked") };
  });
}

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const errors = [];

    for (const theme of ["dark", "light"]) for (const width of [260, 440]) {
      const page = await browser.newPage({ viewport: { width: 1400, height: 1200 } });
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.addInitScript(({ width, theme }) => {
        localStorage.setItem("claunch_railw:/", String(width));
        localStorage.setItem("claunch.theme", theme);
      }, { width, theme });
      await page.goto(`http://127.0.0.1:${server.address().port}/boot.html`);
      await page.locator('#session-list li[data-name="ready"]').waitFor();
      /* The rail rows are fetched after boot; wait for the mark itself so the
         measurement is not racing the first paint. */
      await page.locator('#session-list li[data-name="ready"] .sess-cflow2-defupd').waitFor();
      const chip = await chipColours(page);

      const measured = await page.evaluate(() => {
        const out = {};
        for (const name of ["ready", "blocked", "quiet"]) {
          const li = document.querySelector(`#session-list li[data-name="${name}"]`);
          const line = li && li.querySelector(".sess-cflow2");
          const mark = line && line.querySelector(".sess-cflow2-defupd");
          if (!mark) { out[name] = { present: false }; continue; }
          const b = mark.getBoundingClientRect();
          const lb = line.getBoundingClientRect();
          const cs = getComputedStyle(mark);
          /* The strike that tells a refusal apart from an offer without
             colour (claunch-wlk4s). Read off the pseudo-element's COMPUTED
             style, not the stylesheet text: what a reader sees is the box
             the browser lays out, and a rule that never applies (a typo in
             the selector) still reads fine as text. */
          const after = getComputedStyle(mark, "::after");
          const strike = after.content && after.content !== "none"
            ? { borderTopWidth: after.borderTopWidth, borderTopStyle: after.borderTopStyle,
                colour: after.borderTopColor, transform: after.transform,
                width: after.width }
            : null;
          out[name] = {
            present: true,
            text: mark.textContent,
            className: mark.className,
            title: mark.title,
            width: b.width, height: b.height,
            /* painted inside the row line it belongs to */
            contained: b.width > 0 && b.height > 0
              && b.left >= lb.left - 0.5 && b.right <= lb.right + 0.5,
            colour: cs.color,
            strike,
            lineAvailable: line.clientWidth,
            lineNeeded: line.scrollWidth,
            railMode: li.dataset.railMode,
          };
        }
        return out;
      });
      console.log(JSON.stringify({ width, theme, chip, measured }));

      const ready = measured.ready;
      const blocked = measured.blocked;
      assert.equal(ready.present, true, `${theme} ${width}px: the ready verdict draws a mark`);
      assert.equal(blocked.present, true, `${theme} ${width}px: the blocked verdict draws a mark`);
      assert.equal(measured.quiet.present, false,
        `${theme} ${width}px: a run with no verdict draws nothing`);

      assert.equal(ready.text, "⇧", "the rail mark is the header's glyph");
      assert.ok(ready.className.includes("sess-cflow2-defupd-ready"), ready.className);
      assert.ok(blocked.className.includes("sess-cflow2-defupd-blocked"), blocked.className);

      for (const [name, m] of [["ready", ready], ["blocked", blocked]]) {
        assert.ok(m.width > 0 && m.height > 0,
          `${theme} ${width}px: the ${name} mark has a painted box (${m.width}x${m.height})`);
        assert.ok(m.contained,
          `${theme} ${width}px: the ${name} mark is painted inside its row`);
        assert.ok(m.lineAvailable >= m.lineNeeded,
          `${theme} ${width}px: the row line clips the mark `
          + `(${m.lineAvailable}px available, ${m.lineNeeded}px needed)`);
        assert.ok(m.width < m.lineAvailable,
          `${theme} ${width}px: the ${name} mark is narrower than the line it sits in`);
      }

      /* The two verdicts are told apart by colour, and the colours are the
         header chip's own — both read as computed values, so the light theme's
         derived palette is compared against itself rather than against the
         dark hex in the stylesheet. */
      assert.notEqual(ready.colour, blocked.colour,
        `${theme} ${width}px: ready and blocked are different colours`);
      assert.equal(ready.colour, chip.ready,
        `${theme} ${width}px: the ready mark wears the header chip's colour`);
      assert.equal(blocked.colour, chip.blocked,
        `${theme} ${width}px: the blocked mark wears the header chip's blocked colour`);

      assert.ok(ready.title.includes("press to apply"), ready.title);
      assert.ok(blocked.title.includes("1 live frame has no seat"), blocked.title);

      /* The refusal is readable WITHOUT colour (claunch-wlk4s): `blocked`
         carries a painted strike, `ready` does not. This is checked here and
         not only in the contract harness because a `::after` only exists once
         the browser has resolved and laid it out — the text of a stylesheet
         cannot say whether that happened, and a selector that matches nothing
         still reads as a rule. */
      assert.ok(blocked.strike,
        `${theme} ${width}px: the blocked mark paints a strike (::after resolved)`);
      assert.equal(blocked.strike.borderTopStyle, "solid",
        `${theme} ${width}px: the strike is a drawn line, not a blank box`);
      assert.ok(parseFloat(blocked.strike.borderTopWidth) > 0,
        `${theme} ${width}px: the strike has a visible thickness `
        + `(${blocked.strike.borderTopWidth})`);
      assert.equal(blocked.strike.colour, blocked.colour,
        `${theme} ${width}px: the strike is the mark's own colour, not a second palette`);
      assert.notEqual(blocked.strike.transform, "none",
        `${theme} ${width}px: the strike is angled, so it crosses the glyph`);
      assert.equal(ready.strike, null,
        `${theme} ${width}px: the ready mark is not struck through — only a refusal is`);

      await page.close();
    }
    assert.deepEqual(errors, []);
    console.log("raildefupdwidth_browser: ok");
  } finally { await browser.close(); server.close(); }
})().catch((e) => { console.error(e); process.exitCode = 1; server.close(); });
