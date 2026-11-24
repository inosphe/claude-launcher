/* The session header is mounted, not written into index.html (contract
   `claunch-canvas-view-mode-e6w1s` 4절 단계 A, session-header.js).

   Two things have to hold, and only a browser can settle either:

     1. The session screen's mount keeps every `term-*` id, so the seventy
        `$("term-…")` lookups the page already makes keep finding their
        controls. If this broke, the page would throw on the first listener
        and the header would be an inert bar.
     2. A second mount carries no ids at all — an id may appear once per
        document — and still matches the header's look, which the mirrored
        CSS block keys on `data-sh`. If this broke, a tile's header would be
        an unstyled pile of buttons.

   The check is by computed style, not by selector text: a copy whose kill
   button is not red has not been matched by the mirrored rule, whatever the
   stylesheet says. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    // Only the header's own markup and the two scripts that mount it: the
    // whole page would need the daemon (no boot, no route, no socket).
    const start = html.indexOf('<template id="term-header-template">');
    const end = html.indexOf("</template>", start) + "</template>".length;
    const host = html.indexOf('<div id="term-header-host"></div>');
    const tpl = html.slice(start, end);
    const shell = html.slice(host, host + '<div id="term-header-host"></div>'.length);
    await page.setContent(`<div id="layout">${shell}${tpl}</div>`);
    await page.addStyleTag({ path: path.join(root, "style.css") });
    await page.addScriptTag({ path: path.join(root, "session-header.js") });
    await page.evaluate(() => {
      const m = SessionHeader.boot();
      m.root.classList.remove("hidden");
    });

    assert.equal(await page.evaluate(() => !!document.getElementById("term-header")), true,
      "SessionHeader.boot() left no #term-header in the document — the page's own " +
      "listeners would find nothing and throw");
    const primed = await page.evaluate(() => {
      const root = document.getElementById("term-header");
      const ids = [...root.querySelectorAll("[id]")].map((el) => el.id);
      return {
        present: !!root,
        ids: ids.length,
        pin: !!document.getElementById("term-pin"),
        kill: !!document.getElementById("term-kill"),
        straySh: root.querySelectorAll("[data-sh]").length,
        radios: [...root.querySelectorAll('input[type="radio"][name]')]
          .map((r) => r.name),
      };
    });
    assert.equal(primed.present, true, "the screen's mount is not in the document");
    assert.equal(primed.pin, true, "term-pin is not reachable by id");
    assert.equal(primed.kill, true, "term-kill is not reachable by id");
    assert(primed.ids >= 49,
      `the screen's mount kept only ${primed.ids} of its 49 control ids`);
    assert.equal(primed.straySh, 0,
      "the screen's mount carries data-sh too, so a tile lookup could reach it");
    assert.equal(primed.radios.length, 2, "the view group is not two radios");
    assert(new Set(primed.radios).size === 1 && primed.radios[0] === "term-view",
      `the screen's view radios are named ${JSON.stringify(primed.radios)}, not term-view`);

    const tile = await page.evaluate(() => {
      const host = document.createElement("div");
      host.id = "tile-host";
      document.getElementById("layout").append(host);
      const m = SessionHeader.mount(host, { visible: true });
      const root = m.root;
      const kill = m.find("term-kill");
      return {
        ids: root.querySelectorAll("[id]").length,
        names: root.querySelectorAll("[data-sh]").length,
        findsKill: !!kill,
        killColor: kill ? getComputedStyle(kill).color : null,
        titleFinds: !!m.find("term-title"),
        // A tile must not be able to find the screen's controls, and the
        // screen must not be able to find the tile's.
        screenSeesTilePin: document.querySelectorAll("#term-pin").length,
        radios: [...root.querySelectorAll('input[type="radio"][name]')].map((r) => r.name),
        headerIdCount: document.querySelectorAll("#term-header").length,
      };
    });
    assert.equal(tile.ids, 0, "the second mount kept ids; two elements would share one");
    assert(tile.names >= 49, `the second mount renamed only ${tile.names} controls`);
    assert.equal(tile.findsKill, true, "a tile cannot find its own kill button");
    assert.equal(tile.titleFinds, true, "a tile cannot find its own title");
    assert.equal(tile.screenSeesTilePin, 1, "the tile added a second #term-pin");
    assert.equal(tile.headerIdCount, 1, "a second #term-header reached the document");
    assert(tile.radios.length === 2 && !tile.radios.includes("term-view"),
      `the tile's view radios are named ${JSON.stringify(tile.radios)}; they must be a ` +
      "group of their own or pressing one unchecks the screen's");
    // The mirrored CSS is what draws the copy: the kill button's own rule.
    const screenKill = await page.evaluate(() =>
      getComputedStyle(document.getElementById("term-kill")).color);
    assert.equal(tile.killColor, screenKill,
      `the copy's kill button is ${tile.killColor}, the screen's is ${screenKill} — ` +
      "the mirrored header rules did not match it");

    assert.deepEqual(errors, [], "page errors: " + errors.join(" | "));
    console.log("session header: 1 screen mount with ids, 1 tile mount without, "
      + "same computed style");
  } finally {
    await browser.close();
  }
})();
