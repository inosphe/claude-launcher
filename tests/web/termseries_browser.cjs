/* The overlay's token timeline chart and its detail modal under a real
   pointer (gds6-zvwm, from claunch-0af4e).

   termseries_check.js runs the chart and the range arithmetic on stub nodes;
   what it cannot show is what a browser does with a chart that is rebuilt
   under the pointer, and with a drag on a real SVG. This runs the real
   termSeries* functions from app.js and the real style.css in Chromium, in a
   layout the overlay uses (throughput block, usage block, the chart block
   with its detail button), and drives it with real mouse input:

   - the chart does not grow on a hover and carries no tooltip;
   - the `detail` button opens the modal, with the grown chart, its axis and
     legend, in the page's own dialog;
   - dragging across the modal chart draws a band and sums that range (tokens
     and estimate) under it; the reset button clears the range;
   - the plot's height axis keeps its labels clear of each other (the geometry
     claunch-nw9ca.1 fixed) in the modal's wider chart too;
   - the modal's chart classes get the light page's colours as the overlay's
     do (the rules are repeated for it, so they can drift);
   - the overlay builds at all: app.js runs under "use strict", where a write
     to an SVG element's read-only className throws (claunch-a27zc.1). */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const STATIC = path.join(__dirname, "../../src/claude_launcher/web/static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const css = fs.readFileSync(path.join(STATIC, "style.css"), "utf8");
const theme = fs.readFileSync(path.join(STATIC, "theme.js"), "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}
const constStart = src.indexOf("const TERM_SERIES_TTL_MS");
const constEnd = src.indexOf("function termSeriesRead(");
if (constStart < 0 || constEnd < 0) throw new Error("cannot locate the series tables");

// The page below stands in for renderTermTps; hold it to the same shape.
const render = slice("renderTermTps");
assert.equal(render.split("termSeriesPanel(").length - 1, 1,
  "renderTermTps builds one chart block, not one per block");
assert.ok(/replaceChildren\(\.\.\.\[lastBox, usageBox, chart\]/.test(render),
  "renderTermTps puts the chart under the last block");
assert.ok(!render.includes("termSeriesMaker("), "renderTermTps no longer grows a chart on a hover");

const page = `<!doctype html><html><head><style>${css}
body { margin: 0; background: #000; }
#term { position: relative; width: 900px; height: 700px; }
#terminal { height: 100%; flex: none; }
#modal-overlay { position: fixed; inset: 0; background: rgba(0, 0, 0, .6); }
#modal-overlay.hidden { display: none; }
#modal-overlay .modal { width: 560px; max-width: calc(100vw - 48px); box-sizing: border-box;
  margin: 40px auto; padding: 16px; }
</style><script>${theme}</script></head><body>
<div id="term"><div id="terminal"><div id="term-tps-overlay"></div></div></div>
<div id="modal-overlay" class="hidden"></div>
<script>
"use strict";  // as app.js runs: an SVG className write throws only then (claunch-a27zc.1)
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}
const fmtAge = (s) => Math.round(s / 60) + "m", usageShort = (n) => String(n);
${src.slice(constStart, constEnd)}
${["termSeriesRead", "termSeriesData", "termSeriesWindow", "termSeriesTotal", "termSeriesIndexAt", "termSeriesScale",
    "termSeriesTicks", "termSeriesTick", "termSeriesTickLabelY", "termSeriesCostText",
    "termSeriesCostParts", "termSeriesCostBox", "termSeriesChart", "termSeriesRange",
    "termSeriesRangeText", "termSeriesPanel", "openTermSeriesDetail"].map(slice).join("\n")}
/* The daemon's answer. The charts cut it to the last 24 hours themselves, so
   the requests are placed in the last hour of the real clock: a fixture on a
   fixed epoch would fall out of the window and draw nothing. The first
   compaction is 30 hours back on purpose: the window has to drop it, or
   termSeriesIndexAt clamps it to the left edge and draws it as if it had just
   happened (gds6-zvwm.3, caught in review). */
const T0 = Math.floor(Date.now() / 1000) - 3600;
const series = (win) => ({
  available: true, window: win, start: T0, until: T0 + 3600, requests: 30, count: 30,
  compactions: [T0 - 30 * 3600, T0 + 1800],
  swaps: [{ at: T0 + 2400, from: "opencode", to: "opencode2" }],
  points: Array.from({ length: 30 }, (_, i) => ({
    t: T0 + i * 120, n: i + 1, count: 1, input: 5, cache_read: (i < 15 ? 50 + i * 10 : 10 + i) * 1000,
    cache_write: 8000, output: 0 })),
  totals: { input: 150, cache_read: 2e6, cache_write: 240000, output: 0 },
  limits: { top: 1e6, sides: [
    { label: "work", window: 1e6, compact: 9e5 }, { label: "lender", window: 1e6, compact: 4.5e5 }] },
});
const api = async (p) => ({ ok: true, json: async () => series(p.includes("window=full") ? "full" : "cap") });
/* The page's one dialog, reduced to what the detail chart uses: the body text
   and the caller's controls, and one button that resolves. */
function showModal(opts) {
  return new Promise((resolve) => {
    const overlay = document.getElementById("modal-overlay");
    overlay.classList.remove("hidden");
    overlay.replaceChildren();
    const box = el("div", "modal");
    box.append(el("h2", "", opts.title), el("p", "", opts.body), opts.controls);
    const row = el("div", "modal-actions");
    for (const a of opts.actions) {
      const b = el("button", "modal-action", a.label);
      b.addEventListener("click", () => {
        overlay.replaceChildren();
        overlay.classList.add("hidden");
        resolve(a.value);
      });
      row.appendChild(b);
    }
    box.appendChild(row);
    overlay.appendChild(box);
  });
}
window.renders = 0;
function renderTermTps() {
  window.renders++;
  const overlay = document.getElementById("term-tps-overlay");
  const lastBox = el("div", "term-tps-last");
  lastBox.appendChild(el("span", "term-tps-big", "42 tok/s"));
  lastBox.appendChild(el("span", "term-tps-small", "last call 3s ago"));
  const usageBox = el("div", "term-usage");
  const usageRow = el("div", "term-usage-row");
  usageRow.append(el("span", "term-usage-who", "claude"), el("span", "term-usage-item low", "5h 12%"),
    el("span", "term-usage-item mid", "7d 60%"), el("span", "term-usage-item high", "7d 95%"));
  usageBox.appendChild(usageRow);
  overlay.replaceChildren(lastBox, usageBox,
    termSeriesPanel("s1", termSeriesWindow(series("full")), null));
}
renderTermTps();
</script></body></html>`;

(async () => {
  const browser = await chromium.launch();
  try {
    const p = await browser.newPage({ viewport: { width: 900, height: 700 } });
    const errors = [];
    p.on("pageerror", (err) => errors.push(err.message));
    await p.setContent(page);
    await p.waitForTimeout(50);
    assert.deepEqual(errors, [], "the overlay builds without an error (a throw here froze the overlay)");
    assert.equal(await p.$$eval("#term-tps-overlay .term-series", (n) => n.length), 1,
      "the overlay draws one chart");
    assert.equal(await p.$$eval("#term-tps-overlay .term-series-detail", (n) => n.length), 1,
      "with its one detail button");
    assert.equal(await p.$eval(".term-series-detail", (n) => n.textContent), "detail");

    /* The window also drops old compactions: drawn, one would be clamped to
       x=0 by termSeriesIndexAt and read as a compaction that just happened
       (gds6-zvwm.3, caught in review). */
    const marks = await p.$$eval("#term-tps-overlay .term-series-compaction",
      (ns) => ns.map((n) => Number(n.getAttribute("x1"))));
    assert.equal(marks.length, 1, "only the compaction inside the window is drawn");
    assert.ok(marks[0] > 1, `the kept compaction is not clamped to the left edge (x=${marks[0]})`);

    /* The button floats in the overlay's empty upper left, not on the chart
       row, and it is readable (gds6-zvwm.3). */
    const chrome = await p.evaluate(() => {
      const box = (sel) => document.querySelector(sel).getBoundingClientRect();
      const btn = document.querySelector("#term-tps-overlay .term-series-detail");
      const style = getComputedStyle(btn);
      return {
        overlay: box("#term-tps-overlay").toJSON(),
        line: box("#term-tps-overlay .term-tps-last").toJSON(),
        chart: box("#term-tps-overlay .term-series-chart").toJSON(),
        button: box("#term-tps-overlay .term-series-detail").toJSON(),
        position: style.position,
        fontSize: style.fontSize,
        fontWeight: style.fontWeight,
      };
    });
    assert.equal(chrome.position, "absolute", "the detail button is floating, out of the block's flow");
    assert.ok(chrome.button.bottom <= chrome.chart.top + 1,
      "it sits above the chart's row, in the overlay's upper left");
    assert.ok(chrome.button.left - chrome.overlay.left < 14,
      `at the overlay's left edge (${(chrome.button.left - chrome.overlay.left).toFixed(1)}px in)`);
    assert.equal(chrome.fontSize, "11px", "and its text is no longer the cramped 10px");
    assert.equal(chrome.fontWeight, "600", "nor the thin weight it had");
    assert.ok(Math.abs(chrome.chart.right - chrome.line.right) < 1.5,
      `the chart stays right-aligned with the lines above it (${chrome.chart.right} vs ${chrome.line.right})`);

    /* On a hover the chart stays small and says nothing. */
    const small = await (await p.$("#term-tps-overlay .term-series")).boundingBox();
    await p.mouse.move(10, 600);
    await p.mouse.move(small.x + small.width / 2, small.y + small.height / 2, { steps: 5 });
    await p.waitForTimeout(120);
    assert.equal(await p.$$eval(".term-series.zoom", (n) => n.length), 0,
      "a hover draws no grown chart any more");
    assert.equal(await p.$eval("#term-tps-overlay .term-series", (n) => n.title), "",
      "and the chart carries no hover title");
    assert.equal(await p.$eval("#term-tps-overlay .term-series-chart", (n) => n.getBoundingClientRect().width), 120,
      "the chart keeps its small width under the pointer");

    /* The button opens the modal with the whole conversation. */
    await p.click(".term-series-detail");
    await p.waitForTimeout(120);
    assert.equal(await p.$$eval("#modal-overlay .term-series-modal", (n) => n.length), 1,
      "the detail button opens the modal");
    const plot = await (await p.$("#modal-overlay .term-series-modal-chart .term-series-chart")).boundingBox();
    assert.equal(Math.round(plot.width), 480, "the modal chart is the wide one");
    const fits = await p.evaluate(() => {
      const holder = document.querySelector("#modal-overlay .term-series-modal-chart");
      return { scroll: holder.scrollWidth, client: holder.clientWidth };
    });
    assert.ok(fits.scroll <= fits.client,
      `the modal chart does not spill into a horizontal scrollbar (${fits.scroll} > ${fits.client})`);
    assert.equal(await p.$eval("#modal-overlay .modal p", (n) => n.textContent),
      "The context size of each request over the last 24 hours, in request order.",
      "the body no longer repeats the drag hint the summary already gives");
    assert.ok(await p.$$eval("#modal-overlay .term-series-modal .term-series-legend", (n) => n.length) === 1,
      "with the legend");
    assert.equal(await p.$eval("#modal-overlay .term-series-ymax", (n) => n.textContent),
      "1M max, context window", "and the height axis' window label");
    assert.equal(await p.$eval(".term-series-modal-summary", (n) => n.textContent),
      "drag across the chart to sum a range", "the summary waits for a drag");
    assert.equal(await p.$eval(".term-series-reset", (n) => n.disabled), true, "and reset is disabled");

    /* The plot's labels stay clear of each other in the wide chart too. */
    const labels = await p.evaluate(() => {
      const boxes = [...document.querySelectorAll("#modal-overlay .term-series-modal .term-series-chart > .term-series-ytick")]
        .filter((n) => !n.textContent.startsWith("compact"))
        .map((n) => { const b = n.getBBox(); return { y: b.y, h: b.height }; });
      let clear = Infinity;
      for (let i = 1; i < boxes.length; i++) clear = Math.min(clear, boxes[i - 1].y - (boxes[i].y + boxes[i].h));
      return { count: boxes.length, clear };
    });
    assert.ok(labels.count >= 4, `the modal chart draws several height rules (got ${labels.count})`);
    assert.ok(labels.clear > 0, `no two labels overlap (closest pair clears ${labels.clear.toFixed(2)}px)`);

    /* Drag a range: the band is drawn and the sentence sums it. */
    const y = plot.y + plot.height / 2;
    await p.mouse.move(plot.x + plot.width * 0.2, y);
    await p.mouse.down();
    await p.mouse.move(plot.x + plot.width * 0.7, y, { steps: 8 });
    await p.mouse.up();
    await p.waitForTimeout(60);
    const band = await p.$("#modal-overlay .term-series-selection");
    assert.ok(band, "the dragged range is drawn as a band");
    const bandBox = await band.boundingBox();
    assert.ok(Math.abs(bandBox.x - (plot.x + plot.width * 0.2)) < 12,
      `the band starts where the drag started (got ${bandBox.x})`);
    const summary = await p.$eval(".term-series-modal-summary", (n) => n.textContent);
    assert.match(summary, /^#\d+–#\d+ · \d+ requests · in \d+ · cached \d+ · write \d+ · out \d+$/,
      `the summary names the range and what it sent, got ${JSON.stringify(summary)}`);
    assert.equal(await p.$eval(".term-series-reset", (n) => n.disabled), false, "reset is enabled with a range");

    /* reset clears it, and a click without a drag selects nothing. */
    await p.click(".term-series-reset");
    assert.equal(await p.$$eval("#modal-overlay .term-series-selection", (n) => n.length), 0,
      "reset clears the band");
    assert.equal(await p.$eval(".term-series-modal-summary", (n) => n.textContent),
      "drag across the chart to sum a range", "and puts the hint back");
    await p.mouse.click(plot.x + plot.width * 0.4, y);
    await p.waitForTimeout(40);
    assert.equal(await p.$$eval("#modal-overlay .term-series-selection", (n) => n.length), 0,
      "a click is not a selection");
    assert.equal(await p.$eval(".term-series-modal-summary", (n) => n.textContent),
      "drag across the chart to sum a range", "and leaves the hint");

    /* A repaint of the overlay must not touch the modal's chart. */
    const before = await p.$eval(".term-series-modal-summary", (n) => n.textContent);
    await p.evaluate(() => renderTermTps());
    assert.equal(await p.$eval(".term-series-modal-summary", (n) => n.textContent), before,
      "the overlay's repaint leaves the detail modal alone");
    assert.equal(await p.$$eval("#modal-overlay .term-series-modal", (n) => n.length), 1,
      "and it stays open");

    /* Closing clears the range; a reopen starts without one. */
    await p.click(".modal-action");
    assert.equal(await p.$$eval("#modal-overlay .term-series-modal", (n) => n.length), 0, "close empties the modal");
    await p.click(".term-series-detail");
    await p.waitForTimeout(80);
    assert.equal(await p.$eval(".term-series-modal-summary", (n) => n.textContent),
      "drag across the chart to sum a range", "a reopened modal starts without a range");

    /* A narrow window: the chart takes the dialog's own width instead of
       spilling into a horizontal scrollbar (gds6-zvwm.3). */
    await p.setViewportSize({ width: 420, height: 700 });
    if (await p.$("#modal-overlay .modal")) await p.click(".modal-action");
    await p.click(".term-series-detail");
    await p.waitForTimeout(150);
    const narrow = await p.evaluate(() => {
      const holder = document.querySelector("#modal-overlay .term-series-modal-chart");
      const chart = holder.querySelector(".term-series-chart");
      return { scroll: holder.scrollWidth, client: holder.clientWidth,
               chart: chart.getBoundingClientRect().width };
    });
    assert.ok(narrow.client < 480, `the narrow dialog is narrower than the detail width (${narrow.client})`);
    assert.equal(Math.round(narrow.chart), Math.round(narrow.client),
      "the chart is drawn at the dialog's width, not the fixed detail width");
    assert.ok(narrow.scroll <= narrow.client,
      `and there is no horizontal scrollbar (${narrow.scroll} > ${narrow.client})`);
    await p.setViewportSize({ width: 900, height: 700 });

    /* The light page: the modal's chart is coloured from the same tokens the
       overlay's chart is (its rules are repeated for it). */
    const chartColour = (themeName) => p.evaluate((themeName) => {
      window.claunchTheme.set(themeName);
      return getComputedStyle(document.querySelector("#modal-overlay .term-series-ytick")).fill;
    }, themeName);
    const darkFill = await chartColour("dark");
    const lightFill = await chartColour("light");
    assert.notEqual(darkFill, lightFill, "the light page changes the modal chart's tick colour");
    await p.close();
  } finally {
    await browser.close();
  }
  console.log("termseries_browser: ok");
})().catch((err) => { console.error(err); process.exit(1); });
