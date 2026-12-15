/* The cli proposal row lays the command and its explanation on separate rows
   and wraps long content instead of clipping it (claunch-2jukq.1).

   The shipped stylesheet and cli-pane.js render the rows; the socket is a
   stub. getBoundingClientRect measures what the browser actually laid out:
     separate -- the command box (cli-suggest-text) ends at or above the top
                 of the explanation (cli-suggest-why) whenever a why is shown;
     wrap     -- a long command and explanation wrap inside the row and do not
                 overflow horizontally (scrollWidth <= clientWidth), with no
                 ellipsis or nowrap style;
     row one  -- who, run and dismiss stay beside the command in the first
                 grid row, run before dismiss. */
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
const { safeListen } = require("./safe_listen.cjs");
const root = path.join(__dirname, "../../src/claude_launcher/web/static");

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    return res.end("{}");
  }
  const name = url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, "");
  try {
    let body = fs.readFileSync(path.join(root, name));
    if (name === "app.js") body = body.toString().replace(/^boot\(\);$/m, '');
    res.setHeader("Content-Type", name.endsWith(".js") ? "application/javascript"
      : name.endsWith(".css") ? "text/css" : "text/html");
    res.end(body);
  } catch { res.statusCode = 404; res.end(); }
});

(async () => {
  await safeListen(server);
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.waitForFunction(() => globalThis.CliPane && globalThis.SplitFrame
      && typeof syncSplitPane === "function", null, { timeout: HARNESS_TIMEOUT });

    await page.evaluate(async () => {
      window.WebSocket = class {
        constructor(url) { this.url = url; this.readyState = 1; window.__ws = this; }
        send() {} close() { this.readyState = 3; }
        frame(o) { this.onmessage({ data: JSON.stringify(o) }); }
      };
      const T = globalThis.Terminal;
      globalThis.Terminal = function (opts) { const t = new T(opts); window.__term = t; return t; };
      globalThis.Terminal.prototype = T.prototype;
      currentName = "suggest";
      currentPage = "terminal";
      setSessLayout("suggest", {
        float: true, split: false, max: false, floatPanes: ["cli"],
        floats: { cli: { w: 560, h: 440, right: 10, bottom: 10 } },
      });
      syncSplitPane();
      await new Promise((r) => setTimeout(r, 400));
      const longText = "make test " + "very-long-argument ".repeat(14) + "tail";
      const longWhy = "explain why ".repeat(20);
      window.__ws.frame({
        type: "init", cols: 72, rows: 24, exited: false, session: "suggest",
        suggestions: [
          { id: "short", session: "suggest", text: "make test", why: "verify" },
          { id: "long", session: "suggest", text: longText, why: longWhy },
          { id: "nowhy", session: "suggest", text: "ls", why: "" },
        ],
      });
      await new Promise((r) => setTimeout(r, 300));
    });

    const rows = await page.evaluate(() => {
      const host = document.querySelector('.float-win[data-kind="cli"]');
      const box = (row, selector) => {
        const el = row.querySelector(selector);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return {
          top: r.top, bottom: r.bottom, left: r.left, right: r.right,
          height: r.height, clientWidth: el.clientWidth, scrollWidth: el.scrollWidth,
          whiteSpace: cs.whiteSpace, textOverflow: cs.textOverflow, display: cs.display,
          text: (el.textContent || "").trim(),
        };
      };
      return [...host.querySelectorAll(".cli-suggest-row")].map((row) => ({
        who: box(row, ".cli-suggest-who"),
        text: box(row, ".cli-suggest-text"),
        why: box(row, ".cli-suggest-why"),
        run: box(row, ".cli-suggest-run"),
        dismiss: box(row, ".cli-suggest-dismiss"),
      }));
    });

    assert.equal(rows.length, 3, "all three proposals drew as rows");
    const [shortRow, longRow, noWhyRow] = rows;

    for (const [i, row] of rows.entries()) {
      for (const key of ["who", "text", "why", "run", "dismiss"]) {
        assert.ok(row[key], `row ${i}: ${key} is missing`);
      }
      assert.ok(row.text.scrollWidth <= row.text.clientWidth,
        `row ${i}: command overflows horizontally (${row.text.scrollWidth} > ${row.text.clientWidth})`);
      assert.notEqual(row.text.textOverflow, "ellipsis", `row ${i}: command uses ellipsis`);
      assert.notEqual(row.text.whiteSpace, "nowrap", `row ${i}: command is nowrap`);
    }

    // Every row that shows an explanation puts it below the command box.
    for (const [i, row] of [shortRow, longRow].entries()) {
      assert.ok(row.text.bottom <= row.why.top,
        `row ${i}: command bottom (${row.text.bottom}) is not above explanation top (${row.why.top})`);
      assert.ok(row.why.scrollWidth <= row.why.clientWidth,
        `row ${i}: explanation overflows horizontally (${row.why.scrollWidth} > ${row.why.clientWidth})`);
      assert.notEqual(row.why.textOverflow, "ellipsis", `row ${i}: explanation uses ellipsis`);
      assert.notEqual(row.why.whiteSpace, "nowrap", `row ${i}: explanation is nowrap`);
    }

    // The long content really wrapped onto more than one line.
    assert.ok(longRow.text.height > shortRow.text.height,
      `long command did not wrap (${longRow.text.height}px vs ${shortRow.text.height}px)`);
    assert.ok(longRow.why.height > shortRow.why.height,
      `long explanation did not wrap (${longRow.why.height}px vs ${shortRow.why.height}px)`);

    // who, run and dismiss stay in the first grid row beside the command.
    assert.ok(longRow.who.right <= longRow.text.left + 1,
      `who is not left of the command (${longRow.who.right} > ${longRow.text.left})`);
    assert.ok(longRow.run.left >= longRow.text.right - 1,
      `run is not right of the command (${longRow.run.left} < ${longRow.text.right})`);
    assert.ok(longRow.dismiss.left >= longRow.run.right - 1,
      `dismiss is not right of run (${longRow.dismiss.left} < ${longRow.run.right})`);
    assert.ok(Math.abs(longRow.run.top - longRow.text.top) < 1,
      `run is not on the command row (${longRow.run.top} vs ${longRow.text.top})`);
    assert.ok(longRow.run.top < longRow.why.top,
      `run does not stay on the first row (${longRow.run.top} >= ${longRow.why.top})`);

    // No explanation: the strip hides its grid row rather than leaving a gap.
    assert.equal(noWhyRow.why.display, "none", "an empty explanation takes no grid row");

    assert.deepEqual(errors, [], "the page raised an error");
    console.log("ok: cli proposal rows separate command and explanation and wrap");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); server.close(); process.exit(1); });
