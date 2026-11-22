/* A tile's header gives up its space in its own column (contract
   `claunch-canvas-view-mode-e6w1s` 4절 단계 B, toolbar.js).

   Stage A made the header mountable; this stage makes the fitting rule per
   mount. The failure it guards is the one a single-fitter toolbar had: the
   second header either never fits (it keeps its full row and overflows its
   tile) or is fitted by the first mount's numbers (a tile's 260px judged by
   the session screen's 1600px column).

   So two headers at two very different widths, each fitted by its own
   instance, and each must end in the state its own width implies: the wide
   one with its labels, the narrow one in glyphs and past them into its own
   `⋯`, with no overflow in either and one menu per header. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");

/* The host and the template, exactly as index.html carries them: mount()
   clones the template, so a fixture with only the mounted bar cannot make a
   second one. */
function headerFixture() {
  const open = '<template id="term-header-template">';
  const at = html.indexOf(open);
  const end = html.indexOf("</template>", at) + "</template>".length;
  const host = '<div id="term-header-host"></div>';
  return host + html.slice(at, end);
}

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 2400, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.setContent(`<div id="layout">${headerFixture()}</div>`);
    await page.addStyleTag({ path: path.join(root, "style.css") });
    await page.addScriptTag({ path: path.join(root, "quietdom.js") });
    await page.addScriptTag({ path: path.join(root, "session-header.js") });
    // app.js mounts the screen's bar before toolbar.js runs in the real page;
    // this fixture does it here for the same order.
    await page.evaluate(() => SessionHeader.boot());
    await page.addScriptTag({ path: path.join(root, "toolbar.js") });
    await page.evaluate(() => {
      SessionHeader.boot();
      const bar = document.getElementById("term-header");
      bar.classList.remove("hidden");
      bar.style.width = "1600px";
      document.getElementById("term-title").textContent = "s7098";
      // A tile's copy: mounted through the module, so it is the real path.
      const host = document.createElement("div");
      host.id = "tile";
      host.style.width = "300px";
      document.getElementById("layout").append(host);
      const m = SessionHeader.mount(host, { visible: true });
      window.tileMount = m;
      m.root.style.width = "300px";
      m.find("term-title").textContent = "s7098";
      // Both bars are fitted on the next frame: toolbar.js sized the screen's
      // bar at load, before this evaluate narrowed it, so it is re-fitted here
      // exactly as a resize would.
      const fit = Toolbar.of(host);
      if (!fit) throw new Error("Toolbar.of(host) returned nothing for a mounted header");
      fit.refit();
      Toolbar.of(bar)?.refit();
    });
    // The toolbar fits on the next frame the schedule asks for.
    const settle = () => page.evaluate(() => new Promise((done) => {
      let n = 6;
      const step = () => (--n ? requestAnimationFrame(step) : done());
      requestAnimationFrame(step);
    }));
    await settle();

    const state = await page.evaluate(() => {
      const read = (bar) => ({
        width: bar.clientWidth,
        scroll: bar.scrollWidth,
        glyphs: bar.querySelectorAll("[data-toolbar-glyph]").length,
        menus: bar.querySelectorAll('[data-sh="term-more"], #term-more').length,
        overflow: bar.querySelectorAll(".toolbar-overflow").length,
        menusOpen: [...bar.querySelectorAll('[data-sh="term-more"], #term-more')]
          .filter((b) => !b.classList.contains("hidden")).length,
        labelled: [...bar.querySelectorAll("button")].filter((b) =>
          !b.hasAttribute("data-toolbar-glyph") && b.textContent.trim().length > 2).length,
      });
      return { screen: read(document.getElementById("term-header")),
               tile: read(window.tileMount.root),
               tileMenuId: window.tileMount.root.querySelector('[data-sh="term-more"]')?.dataset.sh,
               tileMenusInDoc: document.querySelectorAll('#term-overflow-menu').length,
               menusInDoc: document.querySelectorAll('[data-sh="term-overflow-menu"]').length };
    });

    // The screen's bar at 1600px keeps its labels, mostly.
    assert(state.screen.width >= 1500, `the screen's bar measured ${state.screen.width}px`);
    assert(state.screen.scroll <= state.screen.width,
      `the screen's bar overflows: ${state.screen.scroll} > ${state.screen.width}`);
    assert.equal(state.screen.overflow, 0,
      "the wide bar put controls in its menu; the fitting rule did not run at full width");

    // The tile's bar at 300px cannot keep its labels: glyphs, and then the menu.
    assert(state.tile.scroll <= state.tile.width,
      `the tile's bar overflows its own box: ${state.tile.scroll} > ${state.tile.width}`);
    assert(state.tile.glyphs > 5,
      `only ${state.tile.glyphs} of the tile's controls turned into glyphs at 300px`);
    assert(state.tile.menusOpen === 1,
      "the tile's ⋯ is not up: nothing left the row, so the row must still be too wide");

    // Two headers, two menus: one may not be the other's.
    assert.equal(state.tileMenusInDoc, 1,
      "the tile's copy reached for the session screen's menu element");
    assert.equal(state.menusInDoc, 1, "the tile did not get a menu of its own");

    assert.deepEqual(errors, [], "page errors: " + errors.join(" | "));
    console.log(`tile header: 300px -> ${state.tile.glyphs} glyphs, own ⋯ and menu; `
      + `screen header: 1600px -> ${state.screen.glyphs} glyphs, ${state.screen.overflow} in menu`);
  } finally {
    await browser.close();
  }
})();
